"""Media playback, playlists, thumbnails, and preview delegate mixin for TDriveService."""

import asyncio
import logging
import os
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from core_app.core.app_info import OFFICE_DOCUMENT_EXTENSIONS
from core_app.core.errors import ErrorCode
from core_app.presentation.web_bridge.media_playback_coordinator import MediaPlaybackCoordinator

logger = logging.getLogger(__name__)


class MediaPreviewServiceMixin:
    """Mixin delegating streaming, playlists, thumbnails, and document/text previews."""

    if TYPE_CHECKING:
        _file_service: Any
        db_handler: Any
        playlist_manager: Any
        vendor_manager: Any
        video_player: Any

    def _get_file_name_by_id(self, file_id: int, default_name: str = "Unknown Video") -> str:
        with self.db_handler.locked_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT name FROM file_folder_map WHERE id = ?", (file_id,))
            row = cur.fetchone()
            return row['name'] if row else default_name

    def _media(self) -> MediaPlaybackCoordinator:
        """Lazily initialize the media coordinator so __new__-constructed test stubs still work."""
        coord = getattr(self, "_media_coordinator", None)
        if coord is None:
            coord = MediaPlaybackCoordinator(self)
            self._media_coordinator = coord
        return coord

    def stop_video_stream(self) -> None:
        """Cancel any in-flight video prewarm or readahead tasks for the active video."""
        self._media().stop_video_stream()

    def stop_audio_stream(self) -> None:
        """Cancel any in-flight audio prewarm or readahead tasks for the active track."""
        self._media().stop_audio_stream()

    async def play_video(self, file_id: int) -> Dict[str, Any]:
        """Validate the active video file, start the streaming proxy if needed, and return stream URL."""
        return await self._media().play_video(file_id)

    async def play_audio(self, file_id: int) -> Dict[str, Any]:
        """Start streaming proxy if needed and begin headless VLC audio playback on its worker."""
        return await self._media().play_audio(file_id)

    def control_audio(self, action: str, value: int = 0) -> Dict[str, Any]:
        """Dispatch non-blocking audio transport/volume commands."""
        return self._media().control_audio(action, value)

    async def preload_audio(self, file_id: int) -> None:
        """Warm the initial stream chunk (and EOF trailer chunk for M4A containers) in StreamBuffer."""
        await self._media().preload_audio(file_id)

    async def prewarm_video(self, file_id: int) -> None:
        """Start a lightweight hover-intent prewarm of the video head chunk."""
        self._media().prewarm_video(file_id)

    def get_all_audio_files(self) -> Dict[str, Any]:
        """Return all non-trashed cloud audio files."""
        return self._file_service.get_all_audio_files_sync()

    def get_playlists(self) -> Dict[str, Any]:
        """Return summary metadata for all local playlists."""
        return {"success": True, "playlists": self.playlist_manager.get_playlists()}

    def get_playlist_items(self, playlist_id: str) -> Dict[str, Any]:
        """Return resolved tracks for a given local playlist."""
        return self.playlist_manager.get_playlist_items(playlist_id)

    def create_playlist(self, name: str) -> Dict[str, Any]:
        """Create a new local playlist."""
        return self.playlist_manager.create_playlist(name)

    def rename_playlist(self, playlist_id: str, new_name: str) -> Dict[str, Any]:
        """Rename a local playlist."""
        return self.playlist_manager.rename_playlist(playlist_id, new_name)

    def delete_playlist(self, playlist_id: str) -> Dict[str, Any]:
        """Delete a local playlist."""
        return self.playlist_manager.delete_playlist(playlist_id)

    def add_to_playlist(self, playlist_id: str, map_ids: list[int]) -> Dict[str, Any]:
        """Add cloud audio tracks by map ID to a local playlist."""
        return self.playlist_manager.add_items_to_playlist(playlist_id, map_ids)

    def remove_from_playlist(self, playlist_id: str, map_id: int) -> Dict[str, Any]:
        """Remove an audio track from a local playlist."""
        return self.playlist_manager.remove_item_from_playlist(playlist_id, map_id)

    def reorder_playlist_items(self, playlist_id: str, ordered_map_ids: list[int]) -> Dict[str, Any]:
        """Reorder tracks in a local playlist."""
        return self.playlist_manager.reorder_playlist_items(playlist_id, ordered_map_ids)

    def get_media_server_info(self) -> Dict[str, Any]:
        """Return local authenticated HTTP media server port and token when active."""
        vp = getattr(self, "video_player", None)
        if not vp or not getattr(vp, "port", None):
            return {"port": None, "token": None, "base_url": ""}
        return vp.get_server_info()

    async def get_thumbnail_urls(self, folder_id: int) -> Dict[str, Any]:
        """Ensure folder thumbnails exist on disk and return local HTTP URLs instead of base64."""
        if not self.video_player.runner:
            await self.video_player.start()
        if not self.video_player.port:
            return await self._file_service.get_thumbnails(folder_id)
        try:
            map_to_cid = await self._file_service.preview_service.prepare_folder_thumbnail_map_ids(folder_id)
            thumb_urls = {
                str(map_id): self.video_player.get_thumb_url(map_id)
                for map_id in map_to_cid.keys()
            }
            return {"success": True, "thumb_urls": thumb_urls}
        except Exception as exc:
            logger.error("Failed preparing HTTP thumbnail URLs for folder %s: %s", folder_id, exc, exc_info=True)
            return {"success": False, "thumb_urls": {}}

    async def refresh_video_thumbnail(self, map_id: int) -> Dict[str, Any]:
        """Regenerate a video's static thumbnail via the local stream proxy and return a cache-busted URL."""
        vp = getattr(self, "video_player", None)
        if vp is None:
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
        try:
            if not getattr(vp, "runner", None):
                await vp.start()
            if not getattr(vp, "port", None):
                return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
            stream_url = vp.get_stream_url(map_id)
            res = await self._file_service.preview_service.refresh_video_thumbnail(map_id, stream_url)
            if res.get("success"):
                if hasattr(vp, "invalidate_file_info"):
                    vp.invalidate_file_info(map_id)
                thumb_url = vp.get_thumb_url(map_id)
                if thumb_url:
                    res["thumb_url"] = f"{thumb_url}&v={res['version']}"
            return res
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Failed refreshing video thumbnail for map_id=%s: %s", map_id, exc, exc_info=True)
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

    async def repair_target_files(self, items: List[Dict[str, Any]], progress_cb=None) -> Dict[str, Any]:
        """Manually inspect and repair selected active files via HealthMaintenanceService."""
        health_svc = getattr(self, "health_service", None)
        if health_svc is None or not callable(getattr(health_svc, "inspect_and_repair_targets", None)):
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

        vp = getattr(self, "video_player", None)
        if vp is not None:
            try:
                if not getattr(vp, "runner", None):
                    await vp.start()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Failed starting video proxy before manual file repair: %s", exc)

        def _enrich_item(entry: Dict[str, Any]) -> Dict[str, Any]:
            enriched = dict(entry)
            map_id = enriched.get("map_id")
            if enriched.get("thumb_repaired") and map_id is not None and vp is not None:
                try:
                    if hasattr(vp, "invalidate_file_info"):
                        vp.invalidate_file_info(int(map_id))
                    thumb_url = vp.get_thumb_url(int(map_id))
                    if thumb_url:
                        import time

                        enriched["thumb_url"] = f"{thumb_url}&v={int(time.time() * 1000)}"
                except Exception as exc:
                    logger.debug("Failed attaching refreshed thumb_url for map_id=%s: %s", map_id, exc)
            return enriched

        def _wrapped_cb(payload: Dict[str, Any]) -> None:
            if not callable(progress_cb):
                return
            out = dict(payload)
            if isinstance(out.get("item"), dict):
                out["item"] = _enrich_item(out["item"])
            progress_cb(out)

        res = await health_svc.inspect_and_repair_targets(items, progress_cb=_wrapped_cb)
        if isinstance(res, dict) and isinstance(res.get("items"), list):
            res["items"] = [_enrich_item(it) for it in res["items"] if isinstance(it, dict)]
        return res

    async def preload_image(self, map_id: int) -> None:
        """Warm preview cache for an adjacent gallery image without returning base64 over QWebChannel."""
        await self._file_service.preview_service.preload_image(map_id)

    async def get_thumbnails(self, folder_id: int) -> Dict[str, Any]:
        """Fetch base64 thumbnail payloads for items inside folder_id."""
        return await self._file_service.get_thumbnails(folder_id)

    async def get_preview(self, map_id: int) -> Dict[str, Any]:
        """Fetch image preview payload for map_id."""
        return await self._file_service.get_preview(map_id)

    async def _check_document_runtime_ready(self, map_id: int) -> Optional[Dict[str, Any]]:
        """Ensure LibreOffice is installed before converting non-PDF Office documents."""
        if getattr(self, "vendor_manager", None) is None:
            return None
        file_name = await asyncio.to_thread(self._get_file_name_by_id, map_id, "")
        ext = os.path.splitext(file_name)[1].lower()
        if ext in OFFICE_DOCUMENT_EXTENSIONS and not self.vendor_manager.is_installed("LibreOffice"):
            logger.info("LibreOffice runtime missing for Office preview of '%s'", file_name)
            return {
                "success": False,
                "error_code": ErrorCode.COMPONENT_MISSING,
                "missing_component": "LibreOffice",
                "file_name": file_name,
            }
        return None

    async def _ensure_doc_proxy_ready(self) -> bool:
        """Start the localhost media proxy if needed and return True when its HTTP port is active."""
        vp = getattr(self, "video_player", None)
        if not vp:
            return False
        if not getattr(vp, "runner", None) and not getattr(vp, "port", None):
            await vp.start()
        return bool(getattr(vp, "port", None))

    async def get_preview_file(self, map_id: int) -> dict:
        missing = await self._check_document_runtime_ready(map_id)
        if missing is not None:
            return missing
        if await self._ensure_doc_proxy_ready():
            from core_app.application.preview.document.viewer import DocumentPreviewer

            pdf_bytes, is_full, file_name = await DocumentPreviewer.get_preview_bytes(
                map_id, self._file_service, full=False
            )
            if hasattr(self.video_player, "cache_doc_bytes"):
                self.video_player.cache_doc_bytes(map_id, is_full, pdf_bytes)
            return {
                "media_url": self.video_player.get_doc_preview_url(map_id, full=is_full),
                "is_full": is_full,
                "file_name": file_name,
            }
        return await self._file_service.get_preview_file(map_id)

    async def load_full_document(self, map_id: int) -> dict:
        missing = await self._check_document_runtime_ready(map_id)
        if missing is not None:
            return missing
        if await self._ensure_doc_proxy_ready():
            from core_app.application.preview.document.viewer import DocumentPreviewer

            pdf_bytes, is_full, file_name = await DocumentPreviewer.get_preview_bytes(
                map_id, self._file_service, full=True
            )
            if hasattr(self.video_player, "cache_doc_bytes"):
                self.video_player.cache_doc_bytes(map_id, True, pdf_bytes)
            return {
                "media_url": self.video_player.get_doc_preview_url(map_id, full=True),
                "is_full": is_full,
                "file_name": file_name,
            }
        return await self._file_service.load_full_document(map_id)

    async def get_preview_text(self, map_id: int) -> dict:
        return await self._file_service.get_preview_text(map_id)

    async def get_text_page(self, map_id: int, page_index: int) -> dict:
        return await self._file_service.get_text_page(map_id, page_index)

    def _invalidate_media_proxy_caches(self, map_ids: Optional[List[int]] = None) -> None:
        """Evict VideoStreamer RAM caches after rename, trash, deletion, or manual cache clear."""
        vp = getattr(self, "video_player", None)
        if vp is None:
            return
        if not map_ids:
            if hasattr(vp, "invalidate_doc_cache"):
                vp.invalidate_doc_cache()
            if hasattr(vp, "invalidate_file_info"):
                vp.invalidate_file_info()
            return
        for mid in map_ids:
            if hasattr(vp, "invalidate_doc_cache"):
                vp.invalidate_doc_cache(mid)
            if hasattr(vp, "invalidate_file_info"):
                vp.invalidate_file_info(mid)
