"""MSE live capture lifecycle mixin for WebBrowserWorkspace."""

import asyncio
import json
import secrets
from typing import TYPE_CHECKING, Any, Dict

from core_app.application.ingest.mse_capture import MseCaptureSession
from core_app.core import utils
from core_app.core.settings_manager import get_localized_text


class BrowserMseMixin:
    """Mixin isolating MSE capture session setup, polling, drain, save, and cancel flows."""

    if TYPE_CHECKING:
        _current_tab_index: int
        _disposed: bool
        _loop: Any
        _mse_drain_timer: Any
        _mse_state_changed: Any
        _on_tab_drm_detected: Any
        _service: Any
        _tabs: Any
        download_panel: Any

    def _resolve_mse_temp_root(self):
        ingest_svc = getattr(self._service, "ingest_service", None) if self._service else None
        ytdlp_pipe = getattr(ingest_svc, "ytdlp_pipeline", None) if ingest_svc else None
        if ytdlp_pipe is not None and hasattr(ytdlp_pipe, "resolve_temp_root"):
            return ytdlp_pipe.resolve_temp_root()
        return utils.get_user_data_dir() / "ingest_temp"

    def _sync_mse_card_to_tab(self, rec: Dict[str, Any]) -> None:
        sess = rec.get("mse_session")
        if isinstance(sess, MseCaptureSession) and sess.active and not sess.drm_aborted:
            st = sess.get_stats()
            self.download_panel.set_mse_capture_state(
                True,
                video_bytes=st["video_bytes"],
                audio_bytes=st["audio_bytes"],
                total_bytes=st["total_bytes"],
            )
            if not self._mse_drain_timer.isActive():
                self._mse_drain_timer.start()
        else:
            self._mse_drain_timer.stop()
            self.download_panel.set_mse_capture_state(False)

    def _start_mse_capture(self) -> None:
        if not (0 <= self._current_tab_index < len(self._tabs)):
            return
        rec = self._tabs[self._current_tab_index]
        if rec.get("drm_warn"):
            self.download_panel.set_mse_capture_state(
                False,
                note=get_localized_text(
                    "browser.mse_capture_drm_aborted",
                    "DRM-protected stream detected. MSE capture aborted and temp data cleared.",
                ),
            )
            return
        old = rec.pop("mse_session", None)
        if isinstance(old, MseCaptureSession):
            old.cleanup_async(loop=self._loop)
        sess = MseCaptureSession(
            session_id=f"{int(self._current_tab_index)}_{secrets.token_hex(4)}",
            temp_root=self._resolve_mse_temp_root(),
            page_url=str(rec.get("url") or ""),
            title=str(rec.get("title") or "captured_stream"),
        )
        rec["mse_session"] = sess
        page = rec.get("page")
        if page is not None:
            page.runJavaScript("window.__tdriveMseSetEnabled ? window.__tdriveMseSetEnabled(true) : false;")
        self._mse_drain_timer.start()
        self.download_panel.set_mse_capture_state(True)

    def _poll_active_mse_capture(self) -> None:
        if self._disposed or not (0 <= self._current_tab_index < len(self._tabs)):
            self._mse_drain_timer.stop()
            return
        rec = self._tabs[self._current_tab_index]
        sess = rec.get("mse_session")
        if not isinstance(sess, MseCaptureSession) or not sess.active:
            self._mse_drain_timer.stop()
            return
        page = rec.get("page")
        if page is not None:
            page.runJavaScript(
                "window.__tdriveMseDrain ? window.__tdriveMseDrain() : ''",
                lambda raw, r=rec: self._on_mse_drain_result(r, raw),
            )

    def _on_mse_drain_result(self, rec: Dict[str, Any], raw_json: Any) -> None:
        if self._disposed or rec not in self._tabs or not raw_json:
            return
        sess = rec.get("mse_session")
        if not isinstance(sess, MseCaptureSession):
            return
        try:
            payload = json.loads(raw_json) if isinstance(raw_json, str) else dict(raw_json)
        except (ValueError, TypeError):
            return
        if not isinstance(payload, dict):
            return
        if payload.get("drm"):
            self._on_tab_drm_detected(rec, "DRM detected during MSE capture")
            return
        chunks = payload.get("chunks") or []
        if not isinstance(chunks, list) or not chunks:
            return
        active_sess: MseCaptureSession = sess

        def _on_written(
            st: Dict[str, Any],
            r: Dict[str, Any] = rec,
            s: MseCaptureSession = active_sess,
        ) -> None:
            if (
                not self._disposed
                and r in self._tabs
                and self._tabs.index(r) == self._current_tab_index
                and s.active
            ):
                self._mse_state_changed.emit(
                    True,
                    int(st["video_bytes"]),
                    int(st["audio_bytes"]),
                    int(st["total_bytes"]),
                    "",
                )

        sess.enqueue_b64_batch(chunks, loop=self._loop, on_written=_on_written)

    def _stop_and_save_mse_capture(self, save_opts: Dict[str, Any]) -> None:
        if not (0 <= self._current_tab_index < len(self._tabs)):
            return
        rec = self._tabs[self._current_tab_index]
        sess = rec.get("mse_session")
        if not isinstance(sess, MseCaptureSession):
            self._mse_drain_timer.stop()
            self.download_panel.set_mse_capture_state(False)
            return
        self._mse_drain_timer.stop()
        page = rec.get("page")
        if page is not None:
            def _after_final_drain(raw_json, r=rec, opts=None):
                resolved_opts = dict(save_opts or {}) if opts is None else opts
                self._on_mse_drain_result(r, raw_json)
                page.runJavaScript("if (window.__tdriveMseSetEnabled) window.__tdriveMseSetEnabled(false);")
                self._finalize_mse_save(r, resolved_opts)

            page.runJavaScript(
                "window.__tdriveMseDrain ? window.__tdriveMseDrain() : ''",
                _after_final_drain,
            )
        else:
            self._finalize_mse_save(rec, dict(save_opts or {}))

    def _finalize_mse_save(self, rec: Dict[str, Any], save_opts: Dict[str, Any]) -> None:
        sess = rec.pop("mse_session", None)
        if not isinstance(sess, MseCaptureSession):
            self.download_panel.set_mse_capture_state(False)
            return
        if sess.drm_aborted:
            sess.cleanup_async(loop=self._loop)
            self.download_panel.set_mse_capture_state(
                False,
                note=get_localized_text(
                    "browser.mse_capture_drm_aborted",
                    "DRM-protected stream detected. MSE capture aborted and temp data cleared.",
                ),
            )
            return

        if self._loop and self._loop.is_running():
            async def _flush_and_enqueue() -> None:
                await sess.flush_pending_writes()
                st = sess.get_stats()
                if int(st.get("total_bytes") or 0) <= 0:
                    await sess.acleanup()
                    if not self._disposed:
                        self._mse_state_changed.emit(
                            False,
                            0,
                            0,
                            0,
                            get_localized_text(
                                "browser.mse_capture_empty",
                                "No MSE segments captured yet. Play the video while capturing first.",
                            ),
                        )
                    return
                if not self._disposed:
                    self._mse_state_changed.emit(False, 0, 0, 0, "")
                if self._service and hasattr(self._service, "enqueue_mse_mux_ingest"):
                    await self._service.enqueue_mse_mux_ingest(sess, **save_opts)
                else:
                    await sess.acleanup()

            asyncio.run_coroutine_threadsafe(_flush_and_enqueue(), self._loop)
            return

        st = sess.get_stats()
        if int(st.get("total_bytes") or 0) <= 0:
            sess.cleanup_async(loop=self._loop)
            self.download_panel.set_mse_capture_state(
                False,
                note=get_localized_text(
                    "browser.mse_capture_empty",
                    "No MSE segments captured yet. Play the video while capturing first.",
                ),
            )
            return
        self.download_panel.set_mse_capture_state(False)
        sess.cleanup_async(loop=self._loop)

    def _cancel_mse_capture(self) -> None:
        self._mse_drain_timer.stop()
        if 0 <= self._current_tab_index < len(self._tabs):
            rec = self._tabs[self._current_tab_index]
            sess = rec.pop("mse_session", None)
            if isinstance(sess, MseCaptureSession):
                sess.active = False
                sess.cleanup_async(loop=self._loop)
            page = rec.get("page")
            if page is not None:
                page.runJavaScript("if (window.__tdriveMseSetEnabled) window.__tdriveMseSetEnabled(false);")
        self.download_panel.set_mse_capture_state(False)
