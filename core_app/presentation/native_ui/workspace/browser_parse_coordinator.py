"""Media sniffing, DOM scan, DRM inspection, and one-way URL parse coordination mixin."""

import asyncio
import inspect
import json
import logging
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from core_app.application.ingest.mse_capture import MseCaptureSession
from core_app.application.ingest.sniff_worker import SniffWorker
from core_app.application.ingest.url_router import IngestUrlRouter
from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.workspace.download_panel_widget import DownloadPanelWidget
from core_app.presentation.native_ui.workspace.format_catalog import build_format_options
from core_app.presentation.native_ui.workspace.isolated_profile import DOM_MEDIA_SCAN_JS

logger = logging.getLogger(__name__)


class BrowserParseMixin:
    """Mixin encapsulating request-context assembly, sniffing, DOM scans, and URL parsing."""

    if TYPE_CHECKING:
        _browser_ctx: Any
        _candidate_drm_detected: Any
        _candidate_meta_updated: Any
        _current_tab_index: int
        _disposed: bool
        _loop: Any
        _mse_drain_timer: Any
        _parse_result_ready: Any
        _service: Any
        _sync_toolbar_to_current_tab: Any
        _tabs: Any
        download_panel: Any
        navigate_tab_record: Any

        @staticmethod
        def _get_tab_page_title(rec: Dict[str, Any]) -> str: ...

    def _register_playable_page_candidate(self, rec: Dict[str, Any]) -> None:
        """Promote playable media platform URLs (e.g. YouTube Shorts/Watch) over raw adaptive chunks."""
        url = str(rec.get("url") or "").strip()
        if not url or not IngestUrlRouter.is_playable_platform_page(url):
            return
        label = str(rec.get("title") or "").strip() or url
        for cand in rec["candidates"]:
            if cand.get("is_page") and cand.get("url") == url:
                cand["label"] = label
                return
        rec["candidates"].insert(0, {"url": url, "label": label, "strategy": "ytdlp_mux", "is_page": True})

    def _maybe_parse_active_tab(self, force_reparse: bool = False) -> None:
        if not (0 <= self._current_tab_index < len(self._tabs)):
            return
        rec = self._tabs[self._current_tab_index]
        url = str(rec.get("url") or "").strip()
        if not force_reparse and rec.pop("_fallback_nav_url", "") == url:
            return
        if not url or not IngestUrlRouter.is_playable_platform_page(url):
            return
        parsed_meta = rec.get("parsed_meta")
        if (
            not force_reparse
            and isinstance(parsed_meta, dict)
            and parsed_meta.get("url") == url
            and parsed_meta.get("success", True)
        ):
            return
        if rec.get("parsing_url") == url:
            return
        rec["parsing_url"] = url
        self._schedule_parse_url(url, fallback_title=str(rec.get("title") or ""), referer=url)

    def _parse_active_tab_manual(self) -> None:
        """Manually parse formats and scan DOM/iframe media for the active browser page."""
        if not (0 <= self._current_tab_index < len(self._tabs)):
            return
        rec = self._tabs[self._current_tab_index]
        self._scan_tab_dom_media(rec)
        url = str(rec.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            return
        rec["parsed_meta"] = None
        rec["parsing_url"] = url
        self._schedule_parse_url(url, fallback_title=str(rec.get("title") or ""), referer=url)

    def _on_panel_parse_url_requested(self, url: str, title: str) -> None:
        """Parse a user-clicked sniffed stream or playlist entry with the active page as Referer."""
        clean_url = str(url or "").strip()
        if not clean_url.lower().startswith(("http://", "https://")):
            return
        referer, extra_headers = self._lookup_candidate_context(clean_url)
        self._schedule_parse_url(clean_url, fallback_title=title, referer=referer, extra_headers=extra_headers)

    def _lookup_candidate_context(
        self, target_url: str, fallback_referer: str = "", extra_headers: Optional[Dict[str, str]] = None
    ) -> Tuple[str, Dict[str, str]]:
        """Resolve candidate Referer and extra headers from the active tab record."""
        referer = fallback_referer
        headers = dict(extra_headers or {})
        if 0 <= self._current_tab_index < len(self._tabs):
            rec = self._tabs[self._current_tab_index]
            for cand in rec.get("candidates") or []:
                if cand.get("url") == target_url:
                    if not referer and cand.get("referer"):
                        referer = str(cand["referer"])
                    if isinstance(cand.get("headers"), dict) and not headers:
                        headers = dict(cand["headers"])
                    break
            if not referer:
                tab_url = str(rec.get("url") or "").strip()
                if tab_url.lower().startswith(("http://", "https://")):
                    referer = tab_url
        return referer, headers

    def _build_request_context(
        self,
        url: str,
        referer: str = "",
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[List[Dict[str, Any]], Dict[str, str]]:
        """Gather browser cookies and User-Agent/Referer/auth headers for url."""
        cookies: List[Dict[str, Any]] = []
        seen_keys = set()
        for target in (url, referer):
            if not target or not str(target).lower().startswith(("http://", "https://")):
                continue
            for c in self._browser_ctx.get_cookies_for_url(target):
                key = (c.get("domain", ""), c.get("path", "/"), c.get("name", ""))
                if key not in seen_keys:
                    seen_keys.add(key)
                    cookies.append(c)
        headers: Dict[str, str] = {"User-Agent": self._browser_ctx.get_user_agent()}
        if referer and str(referer).lower().startswith(("http://", "https://")):
            headers["Referer"] = str(referer)
        for k, v in (extra_headers or {}).items():
            kl = str(k or "").strip()
            if not kl or kl.lower() == "cookie" or not v:
                continue
            headers[kl] = str(v)
        return cookies, headers

    @staticmethod
    def _callable_accepts_kwargs(fn: Any, names: Tuple[str, ...]) -> bool:
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return True
        return all(n in params for n in names)

    def _on_tab_drm_detected(self, rec: Dict[str, Any], _msg: str) -> None:
        rec["drm_warn"] = get_localized_text(
            "browser.drm_warning",
            "DRM-protected stream detected (EME). Downloading is unsupported.",
        )
        mse_sess = rec.get("mse_session")
        if isinstance(mse_sess, MseCaptureSession):
            mse_sess.abort_for_drm(_msg or "EME DRM detected", async_cleanup=True, loop=self._loop)
            rec["mse_session"] = None
            page = rec.get("page")
            if page is not None:
                page.runJavaScript("if (window.__tdriveMseAbortDrm) window.__tdriveMseAbortDrm();")
        if rec in self._tabs and self._tabs.index(rec) == self._current_tab_index:
            self._mse_drain_timer.stop()
            self.download_panel.set_drm_warning(rec["drm_warn"])
            if isinstance(mse_sess, MseCaptureSession):
                self.download_panel.set_mse_capture_state(
                    False,
                    note=get_localized_text(
                        "browser.mse_capture_drm_aborted",
                        "DRM-protected stream detected. MSE capture aborted and temp data cleared.",
                    ),
                )

    def _inspect_candidate_async(
        self,
        target_rec: Dict[str, Any],
        media_url: str,
        referer: str,
        headers: Dict[str, str],
        cookies: List[Dict[str, Any]],
    ) -> None:
        ingest_svc = getattr(self._service, "ingest_service", None) if self._service else None
        sniff_worker = getattr(ingest_svc, "sniff_worker", None) if ingest_svc else None
        inspect_fn = getattr(sniff_worker, "inspect_candidate", None) if sniff_worker else None
        if not (inspect.iscoroutinefunction(inspect_fn) and self._loop and self._loop.is_running()):
            return
        probed = target_rec.setdefault("_probed_urls", set())
        if media_url in probed:
            return
        probed.add(media_url)

        async def _check_candidate():
            try:
                res = await inspect_fn(media_url, headers=headers, cookies=cookies, first_party_url=referer)
                if not isinstance(res, dict) or self._disposed:
                    return
                if res.get("is_drm"):
                    self._candidate_drm_detected.emit(target_rec, str(res.get("drm_reason") or "DRM"))
                est_bytes = int(res.get("estimated_bytes") or res.get("content_length") or 0)
                meta_update = {
                    "size_bytes": max(0, est_bytes),
                    "is_size_estimated": bool(res.get("is_size_estimated")),
                    "is_drm": bool(res.get("is_drm")),
                    "size_probed": True,
                }
                if hasattr(self, "_candidate_meta_updated"):
                    self._candidate_meta_updated.emit(target_rec, media_url, meta_update)
            except Exception as exc:
                logger.debug("Candidate inspection skipped for %s: %s", media_url, exc)

        asyncio.run_coroutine_threadsafe(_check_candidate(), self._loop)

    def _on_candidate_meta_updated(self, rec: Dict[str, Any], media_url: str, meta: Dict[str, Any]) -> None:
        if self._disposed or rec not in self._tabs or not isinstance(meta, dict):
            return
        updated = False
        for cand in rec.get("candidates") or []:
            if cand.get("url") == media_url:
                for key in ("size_bytes", "is_size_estimated", "is_drm", "size_probed"):
                    if key in meta:
                        cand[key] = meta[key]
                updated = True
                break
        if updated and self._tabs.index(rec) == self._current_tab_index and not self.download_panel.isHidden():
            self.download_panel.show_sniffed_candidates(
                rec["candidates"], page_title=self._get_tab_page_title(rec)
            )

    def _resolve_candidate_tab(self, first_party: str) -> Optional[Dict[str, Any]]:
        """Match a sniffed request's first_party URL to its owning tab before falling back to active tab."""
        clean_fp = str(first_party or "").strip()
        if clean_fp:
            for rec in self._tabs:
                if str(rec.get("url") or "").strip() == clean_fp:
                    return rec
            fp_parsed = urlparse(clean_fp)
            fp_origin = (fp_parsed.scheme.lower(), fp_parsed.netloc.lower())
            if fp_origin[0] and fp_origin[1]:
                for rec in self._tabs:
                    rec_url = str(rec.get("url") or "").strip()
                    if not rec_url:
                        continue
                    rp = urlparse(rec_url)
                    if (rp.scheme.lower(), rp.netloc.lower()) == fp_origin:
                        return rec
        if 0 <= self._current_tab_index < len(self._tabs):
            return self._tabs[self._current_tab_index]
        return None

    def _on_candidate_captured(self, first_party: str, media_url: str) -> None:
        target_rec = self._resolve_candidate_tab(first_party)
        if target_rec is None:
            return
        if any(c.get("url") == media_url for c in target_rec["candidates"]):
            return
        referer = first_party or str(target_rec.get("url") or "")
        strat = DownloadPanelWidget._infer_strategy(media_url)
        label = urlparse(media_url).path.rsplit("/", 1)[-1][:50] or media_url.rsplit("/", 1)[-1][:50]
        target_rec["candidates"].append({
            "url": media_url,
            "label": label,
            "strategy": strat,
            "referer": referer,
        })
        if self._tabs.index(target_rec) == self._current_tab_index:
            self._sync_toolbar_to_current_tab()
            if not self.download_panel.isHidden():
                self.download_panel.show_sniffed_candidates(
                    target_rec["candidates"], page_title=self._get_tab_page_title(target_rec)
                )

        if SniffWorker.is_candidate_url(media_url):
            cookies, headers = self._build_request_context(media_url, referer=referer)
            self._inspect_candidate_async(target_rec, media_url, referer, headers, cookies)

    def _on_js_sniffed_media(self, rec: Dict[str, Any], payload: Dict[str, Any]) -> None:
        """Register extensionless or disguised-extension streams detected by Content-Type/payload hooks."""
        if self._disposed or not isinstance(payload, dict) or rec not in self._tabs:
            return
        media_url = str(payload.get("url") or "").strip()
        if not media_url.lower().startswith(("http://", "https://")):
            return
        host = (urlparse(media_url).hostname or "").lower()
        if host == "googlevideo.com" or host.endswith(".googlevideo.com"):
            return

        kind = str(payload.get("kind") or "").lower()
        referer = str(payload.get("referer") or rec.get("url") or "").strip()
        raw_headers = payload.get("headers")
        headers = (
            {str(k): str(v) for k, v in raw_headers.items() if str(k).lower() != "cookie" and v}
            if isinstance(raw_headers, dict)
            else {}
        )
        origin = str(payload.get("origin") or "").strip()
        if origin and origin != "null" and not any(k.lower() == "origin" for k in headers):
            headers["Origin"] = origin

        size_bytes = max(0, int(payload.get("content_length") or 0))
        existing = next((c for c in rec["candidates"] if c.get("url") == media_url), None)
        if existing is not None:
            if referer and not existing.get("referer"):
                existing["referer"] = referer
            if size_bytes > 0 and not int(existing.get("size_bytes") or 0):
                existing["size_bytes"] = size_bytes
                existing["is_size_estimated"] = False
            if headers:
                merged = dict(existing.get("headers") or {})
                merged.update(headers)
                existing["headers"] = merged
            return

        strat = "sniffed_hls" if kind in ("hls", "dash") else DownloadPanelWidget._infer_strategy(media_url)
        path_tail = urlparse(media_url).path.rsplit("/", 1)[-1][:50] or host[:50]
        rec["candidates"].append({
            "url": media_url,
            "label": f"[{kind.upper()}] {path_tail}" if kind in ("hls", "dash") else path_tail,
            "strategy": strat,
            "referer": referer,
            "headers": headers,
            "size_bytes": size_bytes,
            "is_size_estimated": False,
        })
        if self._tabs.index(rec) == self._current_tab_index:
            self._sync_toolbar_to_current_tab()
            if not self.download_panel.isHidden():
                self.download_panel.show_sniffed_candidates(
                    rec["candidates"], page_title=self._get_tab_page_title(rec)
                )

        if kind in ("hls", "dash") or size_bytes <= 0:
            cookies, req_hdrs = self._build_request_context(media_url, referer=referer, extra_headers=headers)
            self._inspect_candidate_async(rec, media_url, referer, req_hdrs, cookies)

    def _scan_tab_dom_media(self, rec: Dict[str, Any]) -> None:
        """Inspect DOM <video>/<audio>/<source>/<iframe> tags for embedded media URLs."""
        page = rec.get("page")
        if page is None or self._disposed:
            return
        page.runJavaScript(DOM_MEDIA_SCAN_JS, lambda raw, r=rec: self._apply_dom_scan_result(r, raw))

    def _apply_dom_scan_result(self, rec: Dict[str, Any], raw_result: Any) -> None:
        if self._disposed or rec not in self._tabs or not raw_result:
            return
        try:
            data = json.loads(raw_result) if isinstance(raw_result, str) else dict(raw_result)
        except (ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return

        page_url = str(data.get("page_url") or rec.get("url") or "").strip()
        origin = str(data.get("origin") or "").strip()
        headers = {"Origin": origin} if origin and origin != "null" else {}
        added = False

        for item in data.get("media") or []:
            if not isinstance(item, dict):
                continue
            u = str(item.get("url") or "").strip()
            if not u.lower().startswith(("http://", "https://")):
                continue
            if any(c.get("url") == u for c in rec["candidates"]):
                continue
            strat = DownloadPanelWidget._infer_strategy(u)
            lbl = str(item.get("label") or urlparse(u).path.rsplit("/", 1)[-1] or "Media")[:55]
            rec["candidates"].append({
                "url": u,
                "label": lbl,
                "strategy": strat,
                "referer": page_url,
                "headers": dict(headers),
            })
            added = True
            if SniffWorker.is_candidate_url(u):
                cookies, req_hdrs = self._build_request_context(u, referer=page_url, extra_headers=headers)
                self._inspect_candidate_async(rec, u, page_url, req_hdrs, cookies)

        for fr in data.get("iframes") or []:
            if not isinstance(fr, dict):
                continue
            u = str(fr.get("url") or "").strip()
            if not u.lower().startswith(("http://", "https://")):
                continue
            if any(c.get("url") == u for c in rec["candidates"]):
                continue
            lbl = str(fr.get("label") or urlparse(u).netloc or "Embedded Player")[:55]
            rec["candidates"].append({
                "url": u,
                "label": f"[iframe] {lbl}",
                "strategy": "ytdlp_mux",
                "referer": page_url,
                "headers": dict(headers),
            })
            added = True

        if added and self._tabs.index(rec) == self._current_tab_index:
            self._sync_toolbar_to_current_tab()
            if not self.download_panel.isHidden():
                self.download_panel.show_sniffed_candidates(
                    rec["candidates"], page_title=self._get_tab_page_title(rec)
                )

    def _schedule_parse_url(
        self,
        url: str,
        fallback_title: str = "",
        referer: str = "",
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.download_panel.show_parsing_state(url, title=fallback_title)
        if not self._service or not self._loop or not self._loop.is_running():
            self._parse_result_ready.emit(
                url,
                {
                    "success": True,
                    "url": url,
                    "strategy": DownloadPanelWidget._infer_strategy(url),
                    "title": fallback_title or url,
                },
            )
            return

        effective_referer, effective_extra = self._lookup_candidate_context(
            url, fallback_referer=referer, extra_headers=extra_headers
        )
        cookies, headers = self._build_request_context(
            url, referer=effective_referer, extra_headers=effective_extra
        )
        pass_context = self._callable_accepts_kwargs(self._service.parse_ingest_url, ("cookies", "headers"))

        async def _do_parse():
            try:
                if pass_context:
                    res = await self._service.parse_ingest_url(url, cookies=cookies, headers=headers)
                else:
                    res = await self._service.parse_ingest_url(url)
            except Exception as exc:
                logger.warning("Ingest URL parse failed for %s: %s", url, exc)
                res = {"success": False, "url": url}
            if not isinstance(res, dict):
                res = {"success": False, "url": url}
            if not res.get("url"):
                res["url"] = url
            if not res.get("title") and fallback_title:
                res["title"] = fallback_title
            if not res.get("strategy"):
                res["strategy"] = DownloadPanelWidget._infer_strategy(url)
            # Marshal parsed metadata safely from the asyncio worker thread back to the Qt GUI thread
            self._parse_result_ready.emit(url, res)

        asyncio.run_coroutine_threadsafe(_do_parse(), self._loop)

    def _on_parse_result_ready(self, url: str, res: Dict[str, Any]) -> None:
        clean_url = str(url or "").strip()
        payload = dict(res or {})
        if not payload.get("url"):
            payload["url"] = clean_url
        active_url = ""
        active_rec = None
        if 0 <= self._current_tab_index < len(self._tabs):
            active_rec = self._tabs[self._current_tab_index]
            active_url = str(active_rec.get("url") or "").strip()
        for rec in self._tabs:
            if rec.get("url") == clean_url or rec.get("parsing_url") == clean_url:
                if rec.get("parsing_url") == clean_url:
                    rec["parsing_url"] = ""
                if rec.get("url") == clean_url:
                    rec["parsed_meta"] = payload
                    best_est = int(payload.get("estimated_size") or payload.get("content_length") or 0)
                    if best_est <= 0 and payload.get("formats"):
                        opts = build_format_options(
                            payload.get("formats") or [],
                            track_mode="av",
                            duration=float(payload.get("duration") or 0.0),
                        )
                        if opts:
                            best_est = int(opts[0].get("estimated_bytes") or 0)
                    if payload.get("title") or best_est > 0:
                        for cand in rec.get("candidates") or []:
                            if cand.get("is_page") and cand.get("url") == clean_url:
                                if payload.get("title"):
                                    cand["label"] = str(payload["title"])
                                if best_est > 0:
                                    cand["size_bytes"] = best_est
                                    cand["is_size_estimated"] = True
                                    cand["size_probed"] = True
        if not self.download_panel.isHidden() and (
            not active_url or active_url == clean_url or self.download_panel._current_url == clean_url
        ):
            self.download_panel.show_parsed_result(payload)
        if (
            active_rec is not None
            and not active_url
            and payload.get("success") is False
            and payload.get("fallback_web")
            and clean_url.lower().startswith(("http://", "https://"))
        ):
            active_rec["parsed_meta"] = payload
            active_rec["_fallback_nav_url"] = clean_url
            self.navigate_tab_record(active_rec, clean_url)
