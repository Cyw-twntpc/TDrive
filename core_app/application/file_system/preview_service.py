import asyncio
import base64
import contextlib
import logging
import os
import random
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.file_system.thumbnail.video_generator import VideoThumbnailGenerator
from core_app.application.preview.image.viewer import ImagePreviewer
from core_app.application.preview.text.viewer import TextPreviewer
from core_app.core import utils
from core_app.core.errors import ErrorCode
from core_app.migrations import VIDEO_THUMBNAIL_EXTENSIONS
from core_app.infrastructure.database.main_db.database import DatabaseConnection, FOLDER_TYPE_SHARED_ROOT
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.infrastructure.telegram import telegram_comms

if TYPE_CHECKING:
    from core_app.core.shared_state import SharedState
    from ..thumbnail.manager import ThumbnailManager

logger = logging.getLogger(__name__)


class PreviewService:
    """Coordinates thumbnails, image/text/file previews, full downloads, and cache eviction."""

    def __init__(
        self,
        shared_state: 'SharedState',
        thumb_manager: 'ThumbnailManager',
        buffer=None,
        preview_cache=None,
    ):
        self.shared_state = shared_state
        self.thumb_manager = thumb_manager
        self.buffer = buffer
        self.preview_cache = preview_cache or PreviewCacheManager()
        self.previewer = ImagePreviewer()
        self._active_preview_downloads: Dict[int, asyncio.Future] = {}
        self._active_doc_downloads: Dict[tuple, asyncio.Future] = {}
        self._active_video_preview_downloads: Dict[int, asyncio.Future] = {}
        self.text_previewer = TextPreviewer(self.preview_cache, self.download_full_file)

    async def get_thumbnails(self, folder_id: int, return_file_id_keys: bool = False) -> Dict[str, Any]:
        """Return base64 thumbnails for a folder, pulling remote thumb packages when missing."""
        try:
            def _get_folder_files_info():
                db = DatabaseConnection()
                with db.locked_connection() as conn:
                    cur = conn.cursor()
                    cur.execute('''
                        SELECT m.id as map_id, m.file_id, f.thumb_src_folder_id, f.has_thumb
                        FROM file_folder_map m
                        JOIN files f ON m.file_id = f.id 
                        WHERE m.folder_id = ?
                    ''', (folder_id,))
                    return cur.fetchall()

            files_info = await asyncio.to_thread(_get_folder_files_info)
            if not files_info:
                return {"success": True, "thumbnails": {}}

            file_ids = [row['file_id'] for row in files_info]
            id_map: Dict[int, list[int]] = {}
            for row in files_info:
                id_map.setdefault(row['file_id'], []).append(row['map_id'])
            thumbs = await asyncio.to_thread(self.thumb_manager.get_thumbnails, file_ids)

            expecting_thumb_file_ids = {row['file_id'] for row in files_info if row['has_thumb'] == 1}
            missing_file_ids = expecting_thumb_file_ids - {int(k) for k in thumbs.keys()}
            stale_folder_ids = await self._find_stale_thumb_folder_ids(
                folder_id, [row for row in files_info if row['has_thumb'] == 1]
            )
            if missing_file_ids or stale_folder_ids:
                await self._download_missing_thumb_packages(
                    folder_id,
                    files_info,
                    missing_file_ids,
                    extra_folder_ids=stale_folder_ids,
                )
                if stale_folder_ids:
                    refreshed = await asyncio.to_thread(self.thumb_manager.get_thumbnails, file_ids)
                    if refreshed:
                        thumbs.update(refreshed)
                else:
                    newly_fetched = await asyncio.to_thread(
                        self.thumb_manager.get_thumbnails, list(missing_file_ids)
                    )
                    if newly_fetched:
                        thumbs.update(newly_fetched)

            mapped = thumbs if return_file_id_keys else self._map_thumbnails_to_map_ids(thumbs, id_map)
            logger.debug(f"PreviewService returning {len(mapped)} thumbnails for {folder_id} (Mapped IDs)")
            return {"success": True, "thumbnails": mapped}
        except Exception as e:
            logger.error(f"Error fetching thumbnails: {e}", exc_info=True)
            return {"success": False, "thumbnails": {}}

    async def prepare_folder_thumbnail_map_ids(self, folder_id: int) -> Dict[int, int]:
        """Ensure folder thumbnails are cached on disk and return {map_id: content_id} without base64."""
        def _get_folder_files_info():
            db = DatabaseConnection()
            with db.locked_connection() as conn:
                cur = conn.cursor()
                cur.execute('''
                    SELECT m.id as map_id, m.file_id, f.thumb_src_folder_id, f.has_thumb
                    FROM file_folder_map m
                    JOIN files f ON m.file_id = f.id
                    WHERE m.folder_id = ? AND f.has_thumb = 1
                ''', (folder_id,))
                return cur.fetchall()

        files_info = await asyncio.to_thread(_get_folder_files_info)
        if not files_info:
            return {}

        file_ids = [row['file_id'] for row in files_info]
        existing_ids = await asyncio.to_thread(self.thumb_manager.get_existing_file_ids, file_ids)
        missing_file_ids = set(file_ids) - existing_ids
        stale_folder_ids = await self._find_stale_thumb_folder_ids(folder_id, files_info)
        if missing_file_ids or stale_folder_ids:
            await self._download_missing_thumb_packages(
                folder_id,
                files_info,
                missing_file_ids,
                extra_folder_ids=stale_folder_ids,
            )
            if missing_file_ids:
                newly_existing = await asyncio.to_thread(
                    self.thumb_manager.get_existing_file_ids, list(missing_file_ids)
                )
                existing_ids |= newly_existing

        return {
            int(row['map_id']): int(row['file_id'])
            for row in files_info
            if int(row['file_id']) in existing_ids
        }

    def _realtime_demand(self, reason: str):
        """Return a realtime demand throttling context when the controller is wired on shared_state."""
        ctrl = getattr(self.shared_state, "realtime_demand_controller", None)
        if ctrl is not None and callable(getattr(ctrl, "demand", None)):
            return ctrl.demand(reason)
        return contextlib.nullcontext()

    async def _find_stale_thumb_folder_ids(self, folder_id: int, files_info) -> set[int]:
        """Return thumbnail source folder IDs whose local cloud-version marker is stale."""
        if not files_info:
            return set()
        getter = getattr(self.thumb_manager, "get_folder_thumbs_versions", None)
        if not callable(getter):
            return set()
        needed_folders = {
            int(row['thumb_src_folder_id'] if row['thumb_src_folder_id'] else folder_id)
            for row in files_info
        }
        if not needed_folders:
            return set()
        folder_ids = list(needed_folders)

        def _get_cloud_folder_versions():
            db = DatabaseConnection()
            rows = []
            with db.locked_connection() as conn:
                cur = conn.cursor()
                for i in range(0, len(folder_ids), 900):
                    batch = folder_ids[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    cur.execute(
                        f"SELECT id, thumbs_db_msg_id FROM folders WHERE id IN ({placeholders})",
                        batch,
                    )
                    rows.extend(cur.fetchall())
            return rows

        rows = await asyncio.to_thread(_get_cloud_folder_versions)
        local_versions = await asyncio.to_thread(getter, folder_ids)
        if not isinstance(local_versions, dict):
            return set()
        return {
            int(row['id'])
            for row in rows
            if row['thumbs_db_msg_id']
            and int(row['thumbs_db_msg_id']) != 0
            and local_versions.get(int(row['id'])) != int(row['thumbs_db_msg_id'])
        }

    async def _download_missing_thumb_packages(
        self,
        folder_id: int,
        files_info,
        missing_file_ids: set[int],
        extra_folder_ids: set[int] | None = None,
    ) -> None:
        """Fetch remote folder thumbnail packages for missing file IDs or stale folders."""
        needed_folders = {
            int(row['thumb_src_folder_id'] if row['thumb_src_folder_id'] else folder_id)
            for row in files_info if row['file_id'] in missing_file_ids
        }
        needed_folders.update(int(fid) for fid in (extra_folder_ids or set()))
        if not needed_folders:
            return

        def _get_package_cloud_info(f_ids):
            db = DatabaseConnection()
            rows = []
            folder_ids = list(f_ids)
            with db.locked_connection() as conn:
                cur = conn.cursor()
                for i in range(0, len(folder_ids), 900):
                    batch = folder_ids[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    cur.execute(
                        f"SELECT id, thumbs_db_msg_id, thumbs_db_hash FROM folders WHERE id IN ({placeholders})",
                        batch,
                    )
                    rows.extend(cur.fetchall())
            return rows

        cloud_packages = await asyncio.to_thread(_get_package_cloud_info, needed_folders)
        client = await utils.ensure_client_connected(self.shared_state)
        if not client:
            return

        sem = asyncio.Semaphore(4)

        async def _download_and_import(pkg):
            g_idx, raw_id = utils.decode_global_msg_id(pkg['thumbs_db_msg_id'])
            target_gid = self.shared_state.get_telegram_group_id(g_idx)
            async with sem:
                logger.debug(f"Downloading thumbs package for folder {pkg['id']} (msg_id: {pkg['thumbs_db_msg_id']})...")
                db_bytes = await telegram_comms.download_data_as_bytes(
                    client, target_gid, [raw_id], pkg['thumbs_db_hash']
                )
            if db_bytes:
                await asyncio.to_thread(self.thumb_manager.import_package_bytes, db_bytes)
                if callable(getattr(self.thumb_manager, "set_folder_thumbs_version", None)):
                    await asyncio.to_thread(
                        self.thumb_manager.set_folder_thumbs_version,
                        int(pkg['id']),
                        int(pkg['thumbs_db_msg_id']),
                    )

        tasks = [
            _download_and_import(pkg)
            for pkg in cloud_packages
            if pkg['thumbs_db_msg_id'] and pkg['thumbs_db_msg_id'] != 0
        ]
        if tasks:
            async with self._realtime_demand("thumb_package"):
                results = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results:
                if isinstance(res, Exception):
                    logger.warning(f"Failed downloading thumbnail package: {res}")

    @staticmethod
    def _map_thumbnails_to_map_ids(thumbs: Dict[str, str], id_map: Dict[int, Any]) -> Dict[str, str]:
        """Translate content file_id thumbnail map into frontend file_folder_map.id keys."""
        mapped_thumbs: Dict[str, str] = {}
        for content_id_str, b64_data in thumbs.items():
            try:
                content_id = int(content_id_str)
                if content_id in id_map:
                    target_ids = id_map[content_id]
                    if isinstance(target_ids, (list, tuple, set)):
                        for mid in target_ids:
                            mapped_thumbs[str(mid)] = b64_data
                    else:
                        mapped_thumbs[str(target_ids)] = b64_data
            except ValueError:
                logger.debug("Skipping invalid content_id: %s", content_id_str)
        return mapped_thumbs

    def _get_file_preview_info_sync(self, map_id: int):
        """Read active (non-trashed) file preview coordinates, content hash, and forward_key from main_db."""
        db = DatabaseConnection()
        FileRepository(db)
        FolderRepository(db)
        TrashRepository(db)
        with db.locked_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                WITH RECURSIVE ancestors(id, parent_id, name) AS (
                    SELECT fd.id, fd.parent_id, fd.name
                    FROM file_folder_map m
                    JOIN folders fd ON m.folder_id = fd.id
                    WHERE m.id = ?
                    UNION ALL
                    SELECT p.id, p.parent_id, p.name
                    FROM folders p
                    JOIN ancestors a ON a.parent_id = p.id
                )
                SELECT f.preview_msg_id, f.preview_hash, f.id as content_id, f.hash as file_hash, f.size, f.forward_key
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                WHERE m.id = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM trash_metadata tm
                      WHERE tm.item_id = m.id AND tm.item_type = 'file'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM ancestors a
                      WHERE a.name = 'Recycle Bin'
                         OR EXISTS (
                             SELECT 1 FROM trash_metadata tm
                             WHERE tm.item_id = a.id AND tm.item_type = 'folder'
                         )
                  )
            """, (map_id, map_id))
            return cur.fetchone()

    async def _get_forwarded_message(self, client, forward_key: str):
        """Resolve a forward_key in forward_db and fetch its Telegram message."""
        from core_app.infrastructure.database.forward_db import ForwardRepository

        media_rec = await asyncio.to_thread(ForwardRepository().get_media_by_key, str(forward_key))
        if not media_rec:
            return None
        msgs = await client.get_messages(
            int(media_rec["telegram_channel_id"]),
            ids=int(media_rec["forward_msg_id"]),
        )
        msg = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
        if not msg or not getattr(msg, "media", None):
            return None
        return msg

    async def _download_forwarded_bytes(self, client, forward_key: str, *, thumb: bool = False) -> Optional[bytes]:
        """Download full media bytes (or thumbnail bytes when thumb=True) from a forwarded Telegram message."""
        msg = await self._get_forwarded_message(client, forward_key)
        if msg is None:
            return None
        if callable(getattr(client, "download_media", None)):
            kwargs: Dict[str, Any] = {"file": bytes}
            if thumb:
                kwargs["thumb"] = -1
            raw = await client.download_media(msg, **kwargs)
            if isinstance(raw, (bytes, bytearray)) and raw:
                return bytes(raw)
            if thumb:
                return None
        if not thumb and callable(getattr(client, "iter_download", None)):
            buf = bytearray()
            stream = client.iter_download(msg.media)
            try:
                async for chunk in stream:
                    if chunk:
                        buf.extend(bytes(chunk))
            finally:
                if hasattr(stream, "aclose"):
                    try:
                        await stream.aclose()
                    except Exception:
                        pass
                elif hasattr(stream, "close"):
                    try:
                        await stream.close()
                    except Exception:
                        pass
            return bytes(buf) if buf else None
        return None

    async def _download_preview_payload(self, client, map_id: int, info) -> Optional[bytes]:
        """Download image preview blob or fall back to forwarded media or small original download."""
        content_id = info['content_id']
        if info['preview_msg_id']:
            logger.debug(f"Downloading preview for file map {map_id} (content {content_id})...")
            g_idx, raw_id = utils.decode_global_msg_id(info['preview_msg_id'])
            target_gid = self.shared_state.get_telegram_group_id(g_idx)
            async with self._realtime_demand("image_preview"):
                return await telegram_comms.download_data_as_bytes(
                    client, target_gid, [raw_id], info['preview_hash']
                )

        forward_key = info['forward_key'] if 'forward_key' in info.keys() else None
        if forward_key:
            logger.debug(f"Downloading forwarded preview for file map {map_id} (content {content_id})...")
            try:
                async with self._realtime_demand("forwarded_preview"):
                    if (info['size'] or 0) <= 32 * 1024 * 1024:
                        return await self._download_forwarded_bytes(client, str(forward_key))
                    return await self._download_forwarded_bytes(client, str(forward_key), thumb=True)
            except Exception as fwd_e:
                logger.warning(f"Forwarded preview download failed for map_id={map_id}: {fwd_e}")
                return None

        logger.debug(f"No preview found for {map_id}, attempting fallback to original file...")
        try:
            assert self.shared_state.metadata_manager is not None
            chunks = await self.shared_state.metadata_manager.get_file_chunks(
                client, self.shared_state.api_id, content_id
            )
            if chunks and len(chunks) == 1:
                g_idx, raw_id = utils.decode_global_msg_id(chunks[0][1])
                target_gid = self.shared_state.get_telegram_group_id(g_idx)
                async with self._realtime_demand("image_preview_fallback"):
                    return await telegram_comms.download_data_as_bytes(
                        client, target_gid, [raw_id], info['file_hash']
                    )
            if chunks and len(chunks) > 1 and (info['size'] or 0) <= 32 * 1024 * 1024:
                return await self.download_full_file(content_id, info['size'], info['file_hash'])
        except Exception as fb_e:
            logger.warning(f"Fallback preview download failed: {fb_e}")
        return None

    async def _cache_and_encode_preview(self, content_id: int, file_hash: str, preview_bytes: bytes) -> str:
        """Populate Tier-1 memory LRU and Tier-2 disk SQLite caches, then return base64 string."""
        self.previewer.cache_preview(content_id, preview_bytes)
        if self.preview_cache:
            await asyncio.to_thread(
                self.preview_cache.put,
                content_id,
                preview_bytes,
                'image_preview',
                file_hash,
                len(preview_bytes),
                None,
                False,
            )
        return await asyncio.to_thread(lambda d: base64.b64encode(d).decode('utf-8'), preview_bytes)

    async def get_preview_bytes(self, map_id: int) -> Optional[bytes]:
        """Resolve raw image preview JPEG bytes from memory LRU, SQLite disk cache, or Telegram with dedup."""
        try:
            info = await asyncio.to_thread(self._get_file_preview_info_sync, map_id)
            if not info:
                logger.error("File not found")
                return None

            content_id = info['content_id']
            cached_mem = self.previewer.get_cached_preview_bytes(content_id)
            if cached_mem:
                return cached_mem

            if self.preview_cache:
                cached = await asyncio.to_thread(
                    self.preview_cache.get, content_id, info['file_hash'], ('image_preview',)
                )
                if cached and cached.get('data'):
                    self.previewer.cache_preview(content_id, cached['data'])
                    return cached['data']

            while content_id in self._active_preview_downloads:
                existing_fut = self._active_preview_downloads[content_id]
                try:
                    return await existing_fut
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.debug(f"In-flight preview download wait failed for content_id={content_id}: {e}")
                    if getattr(existing_fut, 'done', lambda: True)():
                        break

            download_future = asyncio.get_running_loop().create_future()
            download_future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            self._active_preview_downloads[content_id] = download_future

            try:
                client = await utils.ensure_client_connected(self.shared_state)
                if not client:
                    logger.error("Client not connected")
                    if not download_future.done():
                        download_future.set_result(None)
                    return None

                preview_bytes = await self._download_preview_payload(client, map_id, info)
                if preview_bytes:
                    self.previewer.cache_preview(content_id, preview_bytes)
                    if self.preview_cache:
                        await asyncio.to_thread(
                            self.preview_cache.put,
                            content_id,
                            preview_bytes,
                            'image_preview',
                            info['file_hash'],
                            len(preview_bytes),
                            None,
                            False,
                        )
                    if not download_future.done():
                        download_future.set_result(preview_bytes)
                    return preview_bytes

                logger.error("Download failed")
                if not download_future.done():
                    download_future.set_result(None)
                return None
            except asyncio.CancelledError:
                if not download_future.done():
                    download_future.set_exception(RuntimeError(f"In-flight preview download cancelled for content_id={content_id}"))
                raise
            except Exception as exc:
                if not download_future.done():
                    download_future.set_exception(exc)
                raise
            finally:
                if self._active_preview_downloads.get(content_id) is download_future:
                    self._active_preview_downloads.pop(content_id, None)
        except Exception as e:
            logger.error(f"Error fetching preview bytes: {e}", exc_info=True)
            return None

    async def get_video_preview_bytes(self, map_id: int) -> Optional[bytes]:
        """Resolve Animated WebP video preview bytes from Tier-2 disk cache or Telegram without full-file fallback."""
        try:
            info = await asyncio.to_thread(self._get_file_preview_info_sync, map_id)
            if not info or not info['preview_msg_id'] or not info['preview_hash']:
                return None

            content_id = int(info['content_id'])
            file_hash = info['file_hash']
            if self.preview_cache:
                cached = await asyncio.to_thread(
                    self.preview_cache.get, content_id, file_hash, ('video_preview',)
                )
                if cached and cached.get('data'):
                    return cached['data']

            while content_id in self._active_video_preview_downloads:
                existing_fut = self._active_video_preview_downloads[content_id]
                try:
                    return await existing_fut
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.debug(f"In-flight video preview download wait failed for content_id={content_id}: {e}")
                    if getattr(existing_fut, 'done', lambda: True)():
                        break

            download_future = asyncio.get_running_loop().create_future()
            download_future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            self._active_video_preview_downloads[content_id] = download_future

            try:
                client = await utils.ensure_client_connected(self.shared_state)
                if not client:
                    if not download_future.done():
                        download_future.set_result(None)
                    return None

                g_idx, raw_id = utils.decode_global_msg_id(info['preview_msg_id'])
                target_gid = self.shared_state.get_telegram_group_id(g_idx)
                async with self._realtime_demand("video_preview"):
                    data = await telegram_comms.download_data_as_bytes(
                        client, target_gid, [raw_id], info['preview_hash']
                    )
                if data:
                    if self.preview_cache:
                        await asyncio.to_thread(
                            self.preview_cache.put,
                            content_id,
                            data,
                            'video_preview',
                            file_hash,
                            len(data),
                            None,
                            False,
                        )
                    if not download_future.done():
                        download_future.set_result(data)
                    return bytes(data)

                if not download_future.done():
                    download_future.set_result(None)
                return None
            except asyncio.CancelledError:
                if not download_future.done():
                    download_future.set_exception(
                        RuntimeError(f"In-flight video preview download cancelled for content_id={content_id}")
                    )
                raise
            except Exception as exc:
                if not download_future.done():
                    download_future.set_exception(exc)
                raise
            finally:
                if self._active_video_preview_downloads.get(content_id) is download_future:
                    self._active_video_preview_downloads.pop(content_id, None)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error fetching video preview bytes: {e}", exc_info=True)
            return None

    def _get_refresh_video_info_sync(self, map_id: int) -> Optional[Dict[str, Any]]:
        """Read active (non-trashed) video coordinates plus Shared Zone membership for refresh."""
        db = DatabaseConnection()
        with db.locked_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                WITH RECURSIVE ancestors(id, parent_id, name, folder_type) AS (
                    SELECT fd.id, fd.parent_id, fd.name, fd.folder_type
                    FROM file_folder_map m
                    JOIN folders fd ON m.folder_id = fd.id
                    WHERE m.id = ?
                    UNION ALL
                    SELECT p.id, p.parent_id, p.name, p.folder_type
                    FROM folders p
                    JOIN ancestors a ON a.parent_id = p.id
                )
                SELECT f.id as content_id, m.folder_id, m.name, f.size,
                       f.thumb_src_folder_id, COALESCE(f.has_thumb, 0) as has_thumb,
                       EXISTS (
                           SELECT 1 FROM ancestors a
                           WHERE a.folder_type = ?
                       ) as in_shared_zone
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                WHERE m.id = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM trash_metadata tm
                      WHERE tm.item_id = m.id AND tm.item_type = 'file'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM ancestors a
                      WHERE a.name = 'Recycle Bin'
                         OR EXISTS (
                             SELECT 1 FROM trash_metadata tm
                             WHERE tm.item_id = a.id AND tm.item_type = 'folder'
                         )
                  )
                """,
                (map_id, FOLDER_TYPE_SHARED_ROOT, map_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                'content_id': row['content_id'],
                'folder_id': row['folder_id'],
                'name': row['name'],
                'size': row['size'],
                'thumb_src_folder_id': row['thumb_src_folder_id'],
                'has_thumb': row['has_thumb'],
                'in_shared_zone': bool(row['in_shared_zone']),
            }

    async def refresh_video_thumbnail(self, map_id: int, stream_url: str) -> Dict[str, Any]:
        """Regenerate a video's static cover at a random 15%-85% timestamp and sync local/cloud thumbs."""
        try:
            info = await asyncio.to_thread(self._get_refresh_video_info_sync, int(map_id))
            if not info:
                return {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}

            ext = os.path.splitext(str(info.get('name') or ''))[1].lower()
            size = int(info.get('size') or 0)
            if ext not in VIDEO_THUMBNAIL_EXTENSIONS or size <= 0:
                return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}
            if info.get('in_shared_zone'):
                return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}

            if self.shared_state.metadata_manager is None:
                return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

            client = await utils.ensure_client_connected(self.shared_state)
            if not client:
                return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}

            ratio = random.uniform(0.15, 0.85)
            thumb_bytes = await asyncio.to_thread(VideoThumbnailGenerator.generate_at_ratio, stream_url, ratio)
            if not thumb_bytes:
                return {"success": False, "error_code": ErrorCode.TASK_FAILED}

            content_id = int(info['content_id'])
            folder_id = int(info['folder_id'])
            target_folder_id = int(info.get('thumb_src_folder_id') or folder_id)

            prev_raw = await asyncio.to_thread(self.thumb_manager.get_thumbnail_bytes, content_id)
            prev_thumb_bytes = bytes(prev_raw) if isinstance(prev_raw, (bytes, bytearray)) else None

            def _rollback_local_thumb_sync():
                try:
                    if prev_thumb_bytes is not None:
                        self.thumb_manager.save_thumbnails({content_id: prev_thumb_bytes})
                    else:
                        self.thumb_manager.delete_thumbnails([content_id])
                except Exception as rollback_exc:
                    logger.warning(
                        "Failed rolling back local thumbnail for content_id=%s: %s",
                        content_id,
                        rollback_exc,
                    )

            await asyncio.to_thread(self.thumb_manager.save_thumbnails, {content_id: thumb_bytes})
            try:
                synced = await self.shared_state.metadata_manager.update_folder_thumbnails(
                    client,
                    self.shared_state.group_id,
                    target_folder_id,
                    {content_id: thumb_bytes},
                    self.thumb_manager,
                    updated_file_ids=[content_id],
                )
            except asyncio.CancelledError:
                _rollback_local_thumb_sync()
                raise
            except Exception as exc:
                logger.warning(
                    "Cloud thumbnail sync failed after local refresh for map_id=%s content_id=%s: %s",
                    map_id,
                    content_id,
                    exc,
                )
                await asyncio.to_thread(_rollback_local_thumb_sync)
                return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

            if not synced:
                logger.warning(
                    "Cloud thumbnail sync returned False for map_id=%s content_id=%s; rolled back local thumbnail.",
                    map_id,
                    content_id,
                )
                await asyncio.to_thread(_rollback_local_thumb_sync)
                return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

            if int(info.get('has_thumb') or 0) == 0:
                def _mark_has_thumb():
                    db = DatabaseConnection()
                    with db.batch_write():
                        with db.transaction() as conn:
                            cur = conn.cursor()
                            if hasattr(db, "_execute_write"):
                                db._execute_write(
                                    cur,
                                    "UPDATE files SET has_thumb = 1 WHERE id = ? AND COALESCE(has_thumb, 0) != 1",
                                    (content_id,),
                                    score=1,
                                )
                            else:
                                cur.execute(
                                    "UPDATE files SET has_thumb = 1 WHERE id = ? AND COALESCE(has_thumb, 0) != 1",
                                    (content_id,),
                                )

                await asyncio.to_thread(_mark_has_thumb)

            return {
                "success": True,
                "map_id": int(map_id),
                "content_id": content_id,
                "version": int(time.time() * 1000),
            }
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("refresh_video_thumbnail failed for map_id=%s: %s", map_id, exc, exc_info=True)
            return {"success": False, "error_code": ErrorCode.TASK_FAILED}

    async def preload_image(self, map_id: int) -> None:
        """Warm Tier-1/Tier-2 preview caches for an upcoming gallery image."""
        try:
            await self.get_preview_bytes(map_id)
        except Exception as exc:
            logger.debug("Image preload skipped for map_id=%s: %s", map_id, exc)

    async def get_preview(self, map_id: int) -> Dict[str, Any]:
        """Resolve a base64 image preview for QWebChannel compatibility."""
        preview_bytes = await self.get_preview_bytes(map_id)
        if not preview_bytes:
            return {"success": False}
        b64_str = await asyncio.to_thread(lambda d: base64.b64encode(d).decode('utf-8'), preview_bytes)
        return {"success": True, "preview": b64_str}

    async def download_full_file(self, content_id: int, file_size: int, file_hash: str) -> bytes:
        """Download and decrypt all chunks belonging to content_id (or fetch forwarded media directly)."""
        client = await utils.ensure_client_connected(self.shared_state)
        if not client:
            raise ConnectionError("Client not connected")

        def _get_forward_key():
            db = DatabaseConnection()
            with db.locked_connection() as conn:
                row = conn.execute("SELECT forward_key FROM files WHERE id = ?", (int(content_id),)).fetchone()
                return row[0] if row else None

        forward_key = await asyncio.to_thread(_get_forward_key)
        if forward_key:
            async with self._realtime_demand("full_file_forwarded"):
                fwd_bytes = await self._download_forwarded_bytes(client, str(forward_key))
            if fwd_bytes is None:
                raise FileNotFoundError(f"Forwarded media missing for content_id={content_id}")
            return fwd_bytes

        assert self.shared_state.metadata_manager is not None
        chunks = await self.shared_state.metadata_manager.get_file_chunks(
            client, self.shared_state.api_id, content_id
        )
        if not chunks:
            raise FileNotFoundError(f"No chunks found for content_id={content_id}")

        groups_batches: list[tuple[int, list[int]]] = []
        current_target: Optional[int] = None
        current_ids: list[int] = []
        for chunk in chunks:
            g_idx, raw_id = utils.decode_global_msg_id(chunk[1])
            target_gid = self.shared_state.get_telegram_group_id(g_idx)
            if target_gid != current_target:
                if current_ids and current_target is not None:
                    groups_batches.append((current_target, current_ids))
                current_target = target_gid
                current_ids = [raw_id]
            else:
                current_ids.append(raw_id)
        if current_ids and current_target is not None:
            groups_batches.append((current_target, current_ids))

        logger.debug(f"download_full_file: grouped {len(chunks)} chunks into {len(groups_batches)} batches for content_id={content_id}")
        final_bytes = bytearray()
        async with self._realtime_demand("full_file_preview"):
            for target_gid, raw_ids in groups_batches:
                data_part = await telegram_comms.download_data_as_bytes(
                    client, target_gid, raw_ids, file_hash
                )
                if data_part is None:
                    logger.error(f"download_full_file: download failed for group={target_gid}, content_id={content_id}")
                    raise RuntimeError(f"Download failed for content_id={content_id}")
                final_bytes.extend(data_part)

        return bytes(final_bytes)

    async def get_file_info(self, map_id: int) -> dict:
        """Resolve content_id, size, hash, and filename for an active (non-trashed) file_folder_map row."""
        def _sync_query():
            db = DatabaseConnection()
            with db.locked_connection() as conn:
                cur = conn.cursor()
                cur.execute('''
                    WITH RECURSIVE ancestors(id, parent_id, name) AS (
                        SELECT fd.id, fd.parent_id, fd.name
                        FROM file_folder_map m
                        JOIN folders fd ON m.folder_id = fd.id
                        WHERE m.id = ?
                        UNION ALL
                        SELECT p.id, p.parent_id, p.name
                        FROM folders p
                        JOIN ancestors a ON a.parent_id = p.id
                    )
                    SELECT f.id as content_id, f.size, f.hash, m.name, f.forward_key
                    FROM file_folder_map m
                    JOIN files f ON m.file_id = f.id
                    WHERE m.id = ?
                      AND NOT EXISTS (
                          SELECT 1 FROM trash_metadata tm
                          WHERE tm.item_id = m.id AND tm.item_type = 'file'
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM ancestors a
                          WHERE a.name = 'Recycle Bin'
                             OR EXISTS (
                                 SELECT 1 FROM trash_metadata tm
                                 WHERE tm.item_id = a.id AND tm.item_type = 'folder'
                             )
                      )
                ''', (map_id, map_id))
                row = cur.fetchone()
                if not row:
                    raise FileNotFoundError(f"File map_id={map_id} not found")
                return {
                    'content_id': row[0],
                    'size': row[1],
                    'file_hash': row[2],
                    'name': row[3],
                    'forward_key': row[4],
                }
        return await asyncio.to_thread(_sync_query)

    async def get_file_extended_details(self, map_id: int) -> Dict[str, Any]:
        """Fetch extra media/document metadata stored inside the Telegram map JSON."""
        try:
            def _get_db_info():
                db = DatabaseConnection()
                with db.locked_connection() as conn:
                    cur = conn.cursor()
                    cur.execute("""
                        SELECT f.map_msg_id, f.id as real_file_id 
                        FROM file_folder_map m 
                        JOIN files f ON m.file_id = f.id 
                        WHERE m.id = ?
                    """, (map_id,))
                    return cur.fetchone()

            row = await asyncio.to_thread(_get_db_info)
            if not row or not row['map_msg_id']:
                return {"success": False}

            client = await utils.ensure_client_connected(self.shared_state)
            if not client:
                return {"success": False}

            assert self.shared_state.metadata_manager is not None
            map_data = await self.shared_state.metadata_manager.fetch_map_file(
                client, self.shared_state.api_id, row['map_msg_id']
            )
            real_key = str(row['real_file_id'])
            if real_key in map_data and isinstance(map_data[real_key], dict) and 'm' in map_data[real_key]:
                return {"success": True, "metadata": map_data[real_key]['m']}
            return {"success": False}
        except Exception as e:
            logger.error(f"Error fetching extended details for map_id {map_id}: {e}", exc_info=True)
            return {"success": False}

    async def invalidate_deleted_caches(self, deletion_results: List[Dict[str, Any]]) -> None:
        """Evict memory and disk preview/thumbnail/stream caches for orphaned deleted files."""
        orphan_ids = list({
            res['file_id'] for res in (deletion_results or [])
            if isinstance(res, dict) and res.get('orphan') and res.get('file_id')
        })
        if not orphan_ids:
            return
        for fid in orphan_ids:
            if getattr(self, 'previewer', None):
                self.previewer.invalidate(fid)
            if getattr(self, 'text_previewer', None):
                self.text_previewer.invalidate(fid)
            if self.buffer and hasattr(self.buffer, 'invalidate_file'):
                self.buffer.invalidate_file(fid)
        if self.preview_cache:
            await asyncio.to_thread(self.preview_cache.delete_many, orphan_ids)
        if self.thumb_manager and hasattr(self.thumb_manager, 'delete_thumbnails'):
            await asyncio.to_thread(self.thumb_manager.delete_thumbnails, orphan_ids)

    def evict_idle_memory_caches(self, max_idle_seconds: float = 300.0) -> int:
        """Evict idle image and text entries from in-memory caches after inactivity."""
        evicted = 0
        if getattr(self, 'previewer', None) and hasattr(self.previewer, 'evict_idle'):
            evicted += self.previewer.evict_idle(max_idle_seconds)
        if getattr(self, 'text_previewer', None) and hasattr(self.text_previewer, 'evict_idle'):
            evicted += self.text_previewer.evict_idle(max_idle_seconds)
        return evicted

    def clear_memory_caches(self) -> None:
        """Release all in-memory preview caches on logout or shutdown."""
        if getattr(self, 'previewer', None):
            self.previewer.clear_cache()
        if getattr(self, 'text_previewer', None):
            self.text_previewer.clear_cache()
