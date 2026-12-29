import asyncio
import base64
import contextlib
import logging
import os
import random
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.file_system.thumbnail import pack_codec
from core_app.application.file_system.thumbnail.video_generator import VideoThumbnailGenerator
from core_app.application.preview.image.viewer import ImagePreviewer
from core_app.application.preview.ports import MediaChunkMetadataPort
from core_app.application.preview.text.viewer import TextPreviewer
from core_app.core import utils
from core_app.core.errors import ErrorCode
from core_app.migrations import VIDEO_THUMBNAIL_EXTENSIONS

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
        metadata_port: Optional[MediaChunkMetadataPort] = None,
        pack_publisher: Any = None,
        health_service: Any = None,
    ):
        self.shared_state = shared_state
        self.thumb_manager = thumb_manager
        self.buffer = buffer
        self.preview_cache = preview_cache or PreviewCacheManager()
        if metadata_port is None:
            from core_app.infrastructure.media_metadata_adapter import DefaultMediaChunkMetadataAdapter

            metadata_port = DefaultMediaChunkMetadataAdapter()
        self._metadata_port: MediaChunkMetadataPort = metadata_port
        self.pack_publisher = pack_publisher
        self.health_service = health_service
        self.previewer = ImagePreviewer()
        self._active_preview_downloads: Dict[int, asyncio.Future] = {}
        self._active_doc_downloads: Dict[tuple, asyncio.Future] = {}
        self._active_video_preview_downloads: Dict[int, asyncio.Future] = {}
        self.text_previewer = TextPreviewer(self.preview_cache, self.download_full_file)

    def _get_health_service(self) -> Any:
        """Return the attached HealthMaintenanceService, falling back to shared_state."""
        return getattr(self, "health_service", None) or getattr(self.shared_state, "health_service", None)

    @staticmethod
    def _row_field(row: Any, key: str, default: Any = None) -> Any:
        """Safely read a column from sqlite3.Row or dict stubs."""
        try:
            keys = row.keys()
            if key in keys:
                return row[key]
        except Exception:
            pass
        if isinstance(row, dict):
            return row.get(key, default)
        return default

    @staticmethod
    def _is_webp_bytes(data: Optional[bytes]) -> bool:
        """Return True when bytes start with a valid RIFF....WEBP container header."""
        return data is not None and len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"

    def _schedule_reactive_repair(self, kind: str, target_id: int, reason: str) -> None:
        """Fire-and-forget reactive repair so folder browsing stays responsive."""
        health_svc = self._get_health_service()
        if health_svc is None or not callable(getattr(health_svc, "request_reactive_repair", None)):
            return
        coro = health_svc.request_reactive_repair(str(kind), int(target_id), reason=reason)
        creator = getattr(self.shared_state, "create_background_task", None)
        if callable(creator):
            creator(coro)
            return
        try:
            asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            if hasattr(coro, "close"):
                coro.close()

    def _schedule_pack_repair(self, pack_msg_id: int, reason: str) -> None:
        """Fire-and-forget reactive thumb_pack repair so folder browsing stays responsive."""
        self._schedule_reactive_repair("thumb_pack", int(pack_msg_id), reason)

    @staticmethod
    def _decode_and_validate_pack(payload: bytes) -> dict[int, bytes]:
        """Decode a TDTP pack and validate every thumbnail blob on a worker thread."""
        decoded = pack_codec.decode_pack_all(payload)
        return {
            int(fid): blob
            for fid, blob in decoded.items()
            if pack_codec.validate_thumbnail_bytes(blob)
        }

    def _get_client_hub(self):
        """Return the active TelegramClientHub only when it has registered clients."""
        hub = getattr(self.shared_state, "client_hub", None)
        if hub is None or not callable(getattr(hub, "execute", None)):
            return None
        if getattr(hub, "_main_client", None) is None and not getattr(hub, "_worker_bots", None):
            return None
        return hub

    async def _download_via_hub(
        self,
        hub,
        *,
        source: str,
        priority: Any,
        group_id: int,
        raw_ids: list[int],
        crypto_hash: str,
        file_id: Optional[int] = None,
        map_id: Optional[int] = None,
    ) -> Optional[bytes]:
        """Download and decrypt one or more storage-group messages via TelegramClientHub."""
        from core_app.infrastructure.telegram.client_hub import (
            ClientOp,
            RequestScope,
            RoutingPolicy,
        )

        target: dict[str, Any] = {
            "scope": RequestScope.STORAGE_GROUP,
            "group_id": int(group_id),
        }
        if len(raw_ids) == 1:
            target["raw_msg_id"] = int(raw_ids[0])
        else:
            target["batch_targets"] = [int(mid) for mid in raw_ids]
        return await hub.execute(
            {
                "source": source,
                "priority": priority,
                "op": ClientOp.DOWNLOAD_BYTES,
                "target": target,
                "routing": {
                    "policy": RoutingPolicy.OWNER_BOT_OR_MAIN,
                    "allow_main_fallback": True,
                },
                "payload": {
                    "encrypt_mode": "decrypt_chunk",
                    "crypto_hash": str(crypto_hash or ""),
                },
                "observability": {
                    "file_id": file_id,
                    "map_id": map_id,
                },
            }
        )

    async def _download_missing_thumb_packs(
        self, files_info, missing_file_ids: set[int]
    ) -> set[int]:
        """Download unique TDTP packs for missing pack-backed files and warm local cache."""
        if not missing_file_ids:
            return set()
        pack_expected_ids: dict[int, set[int]] = {}
        for row in files_info:
            fid = int(row['file_id'])
            if fid not in missing_file_ids:
                continue
            pid = self._row_field(row, 'thumb_pack_msg_id')
            if pid is not None and int(pid) > 0:
                pack_expected_ids.setdefault(int(pid), set()).add(fid)
        pack_msg_ids = list(pack_expected_ids.keys())
        if not pack_msg_ids:
            return set()

        port = self._get_metadata_port()
        get_packs = getattr(port, "get_thumb_packs", None)
        if not callable(get_packs):
            return set()
        pack_rows = await asyncio.to_thread(get_packs, pack_msg_ids)
        found_pack_ids = {int(row['msg_id']) for row in (pack_rows or []) if row['msg_id']}
        for missing_mid in pack_msg_ids:
            if missing_mid not in found_pack_ids:
                self._schedule_pack_repair(missing_mid, "pack_metadata_missing")
        if not pack_rows:
            return set()
        hub = self._get_client_hub()
        client = None
        if hub is None:
            client = await port.ensure_client_connected(self.shared_state)
            if not client:
                return set()

        sem = asyncio.Semaphore(4)
        hydrated_ids: set[int] = set()

        async def _pull_pack(pkg) -> None:
            msg_id = int(pkg['msg_id'])
            pack_hash = pkg['pack_hash']
            g_idx, raw_id = utils.decode_global_msg_id(msg_id)
            target_gid = self.shared_state.get_telegram_group_id(g_idx)
            async with sem:
                if hub is not None:
                    from core_app.infrastructure.telegram.client_hub import ClientPriority

                    payload = await self._download_via_hub(
                        hub,
                        source="preview.thumb_pack",
                        priority=ClientPriority.P1_INTERACTIVE_UI,
                        group_id=target_gid,
                        raw_ids=[raw_id],
                        crypto_hash=pack_hash,
                    )
                else:
                    payload = await port.download_data_as_bytes(
                        client, target_gid, [raw_id], pack_hash
                    )
            if not payload:
                self._schedule_pack_repair(msg_id, "pack_download_failed")
                return
            try:
                valid_entries = await asyncio.to_thread(self._decode_and_validate_pack, payload)
            except ValueError as exc:
                logger.warning("Corrupt thumbnail pack %s: %s", msg_id, exc)
                self._schedule_pack_repair(msg_id, f"pack_decode_failed:{exc}")
                return
            if not valid_entries:
                self._schedule_pack_repair(msg_id, "pack_empty_or_invalid_entries")
                return
            if self.preview_cache is not None and callable(
                getattr(self.preview_cache, "put_thumbnails_batch", None)
            ):
                await asyncio.to_thread(
                    self.preview_cache.put_thumbnails_batch,
                    valid_entries,
                    pack_msg_id=msg_id,
                )
            elif self.thumb_manager is not None and callable(
                getattr(self.thumb_manager, "save_thumbnails", None)
            ):
                await asyncio.to_thread(self.thumb_manager.save_thumbnails, valid_entries)
            hydrated_ids.update(valid_entries.keys())
            missing_in_valid_pack = sorted(pack_expected_ids.get(msg_id, set()) - set(valid_entries.keys()))
            for fid in missing_in_valid_pack:
                self._schedule_reactive_repair("thumbnail", fid, "missing_entry_in_valid_pack")

        demand_ctx = contextlib.nullcontext() if hub is not None else self._realtime_demand("thumb_package")
        async with demand_ctx:
            results = await asyncio.gather(
                *(_pull_pack(pkg) for pkg in pack_rows), return_exceptions=True
            )
        for pkg, res in zip(pack_rows, results):
            if isinstance(res, Exception):
                msg_id = int(pkg['msg_id'])
                logger.warning("Failed downloading thumbnail pack %s: %s", msg_id, res)
                self._schedule_pack_repair(msg_id, f"pack_fetch_exception:{res}")
        return hydrated_ids

    def _get_metadata_port(self) -> MediaChunkMetadataPort:
        """Return the injected metadata port, lazily creating the default for __new__ stubs."""
        port = getattr(self, "_metadata_port", None)
        if port is None:
            from core_app.infrastructure.media_metadata_adapter import DefaultMediaChunkMetadataAdapter

            port = DefaultMediaChunkMetadataAdapter()
            self._metadata_port = port
        return port

    async def _find_stale_pack_file_ids(self, expecting_rows, file_ids: list[int]) -> set[int]:
        """Return file_ids whose cached thumbnail pack_msg_id differs from main_db."""
        pack_getter = getattr(self.thumb_manager, "get_thumbnail_pack_ids", None)
        if not callable(pack_getter) or not expecting_rows:
            return set()
        db_pack_ids = {
            int(row['file_id']): int(row['thumb_pack_msg_id'])
            for row in expecting_rows
            if self._row_field(row, 'thumb_pack_msg_id') is not None
        }
        if not db_pack_ids:
            return set()
        local_pack_ids = await asyncio.to_thread(pack_getter, list(db_pack_ids.keys()))
        if not isinstance(local_pack_ids, dict):
            return set()
        stale: set[int] = set()
        for fid, expected_pack_id in db_pack_ids.items():
            local_pack_id = local_pack_ids.get(fid)
            if local_pack_id is not None and int(local_pack_id) != expected_pack_id:
                stale.add(fid)
        return stale

    async def get_thumbnails(self, folder_id: int, return_file_id_keys: bool = False) -> Dict[str, Any]:
        """Return base64 thumbnails for a folder, pulling remote thumb packages when missing."""
        try:
            health_svc = self._get_health_service()
            if health_svc is not None and callable(getattr(health_svc, "set_priority_folder", None)):
                health_svc.set_priority_folder(folder_id)

            port = self._get_metadata_port()
            files_info = await asyncio.to_thread(port.get_folder_files_for_thumbnails, folder_id)
            if not files_info:
                return {"success": True, "thumbnails": {}}

            file_ids = [row['file_id'] for row in files_info]
            id_map: Dict[int, list[int]] = {}
            for row in files_info:
                id_map.setdefault(row['file_id'], []).append(row['map_id'])
            thumbs = await asyncio.to_thread(self.thumb_manager.get_thumbnails, file_ids)

            expecting_rows = [row for row in files_info if row['has_thumb'] == 1]
            expecting_thumb_file_ids = {row['file_id'] for row in expecting_rows}
            missing_file_ids = expecting_thumb_file_ids - {int(k) for k in thumbs.keys()}
            stale_pack_ids = await self._find_stale_pack_file_ids(expecting_rows, file_ids)
            pack_missing_ids = {
                int(row['file_id'])
                for row in expecting_rows
                if int(row['file_id']) in missing_file_ids
                and self._row_field(row, 'thumb_pack_msg_id') is not None
            } | stale_pack_ids
            legacy_rows = [
                row for row in expecting_rows if self._row_field(row, 'thumb_pack_msg_id') is None
            ]
            legacy_missing_ids = missing_file_ids - pack_missing_ids

            if pack_missing_ids:
                await self._download_missing_thumb_packs(expecting_rows, pack_missing_ids)

            stale_folder_ids = await self._find_stale_thumb_folder_ids(folder_id, legacy_rows)
            if legacy_missing_ids or stale_folder_ids:
                await self._download_missing_thumb_packages(
                    folder_id,
                    legacy_rows,
                    legacy_missing_ids,
                    extra_folder_ids=stale_folder_ids,
                )
            if stale_folder_ids:
                refreshed = await asyncio.to_thread(self.thumb_manager.get_thumbnails, file_ids)
                if refreshed:
                    thumbs.update(refreshed)
            elif missing_file_ids or stale_pack_ids:
                newly_fetched = await asyncio.to_thread(
                    self.thumb_manager.get_thumbnails, list(missing_file_ids | stale_pack_ids)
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
        health_svc = self._get_health_service()
        if health_svc is not None and callable(getattr(health_svc, "set_priority_folder", None)):
            health_svc.set_priority_folder(folder_id)

        port = self._get_metadata_port()
        files_info = await asyncio.to_thread(
            port.get_folder_files_for_thumbnails, folder_id, only_with_thumb=True
        )
        if not files_info:
            return {}

        file_ids = [row['file_id'] for row in files_info]
        existing_ids = await asyncio.to_thread(self.thumb_manager.get_existing_file_ids, file_ids)
        missing_file_ids = set(file_ids) - existing_ids
        stale_pack_ids = await self._find_stale_pack_file_ids(files_info, file_ids)
        pack_missing_ids = {
            int(row['file_id'])
            for row in files_info
            if int(row['file_id']) in missing_file_ids
            and self._row_field(row, 'thumb_pack_msg_id') is not None
        } | stale_pack_ids
        legacy_rows = [
            row for row in files_info if self._row_field(row, 'thumb_pack_msg_id') is None
        ]
        legacy_missing_ids = missing_file_ids - pack_missing_ids

        if pack_missing_ids:
            await self._download_missing_thumb_packs(files_info, pack_missing_ids)

        stale_folder_ids = await self._find_stale_thumb_folder_ids(folder_id, legacy_rows)
        if legacy_missing_ids or stale_folder_ids:
            await self._download_missing_thumb_packages(
                folder_id,
                legacy_rows,
                legacy_missing_ids,
                extra_folder_ids=stale_folder_ids,
            )
        if missing_file_ids or stale_pack_ids:
            newly_existing = await asyncio.to_thread(
                self.thumb_manager.get_existing_file_ids, list(missing_file_ids | stale_pack_ids)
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
        port = self._get_metadata_port()
        rows = await asyncio.to_thread(port.get_folder_thumbs_versions, folder_ids)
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

        port = self._get_metadata_port()
        cloud_packages = await asyncio.to_thread(port.get_folder_thumb_packages, list(needed_folders))
        hub = self._get_client_hub()
        client = None
        if hub is None:
            client = await port.ensure_client_connected(self.shared_state)
            if not client:
                return

        sem = asyncio.Semaphore(4)

        async def _download_and_import(pkg):
            g_idx, raw_id = utils.decode_global_msg_id(pkg['thumbs_db_msg_id'])
            target_gid = self.shared_state.get_telegram_group_id(g_idx)
            async with sem:
                logger.debug(f"Downloading thumbs package for folder {pkg['id']} (msg_id: {pkg['thumbs_db_msg_id']})...")
                if hub is not None:
                    from core_app.infrastructure.telegram.client_hub import ClientPriority

                    db_bytes = await self._download_via_hub(
                        hub,
                        source="preview.legacy_thumb_pkg",
                        priority=ClientPriority.P1_INTERACTIVE_UI,
                        group_id=target_gid,
                        raw_ids=[raw_id],
                        crypto_hash=pkg['thumbs_db_hash'],
                    )
                else:
                    db_bytes = await port.download_data_as_bytes(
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
            demand_ctx = contextlib.nullcontext() if hub is not None else self._realtime_demand("thumb_package")
            async with demand_ctx:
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
        """Read active (non-trashed) file preview coordinates, content hash, and forward_key via port."""
        return self._get_metadata_port().get_active_file_preview_info(map_id)

    async def _get_forwarded_message(self, client, forward_key: str):
        """Resolve a forward_key via metadata port and fetch its Telegram message."""
        media_rec = await asyncio.to_thread(self._get_metadata_port().get_forwarded_media_by_key, str(forward_key))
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
        port = self._get_metadata_port()
        hub = self._get_client_hub()
        if info['preview_msg_id']:
            logger.debug(f"Downloading preview for file map {map_id} (content {content_id})...")
            g_idx, raw_id = utils.decode_global_msg_id(info['preview_msg_id'])
            target_gid = self.shared_state.get_telegram_group_id(g_idx)
            if hub is not None:
                from core_app.infrastructure.telegram.client_hub import ClientPriority

                return await self._download_via_hub(
                    hub,
                    source="preview.image",
                    priority=ClientPriority.P1_INTERACTIVE_UI,
                    group_id=target_gid,
                    raw_ids=[raw_id],
                    crypto_hash=info['preview_hash'],
                    file_id=int(content_id),
                    map_id=int(map_id),
                )
            async with self._realtime_demand("image_preview"):
                return await port.download_data_as_bytes(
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
                if hub is not None:
                    from core_app.infrastructure.telegram.client_hub import ClientPriority

                    return await self._download_via_hub(
                        hub,
                        source="preview.image_fallback",
                        priority=ClientPriority.P1_INTERACTIVE_UI,
                        group_id=target_gid,
                        raw_ids=[raw_id],
                        crypto_hash=info['file_hash'],
                        file_id=int(content_id),
                        map_id=int(map_id),
                    )
                async with self._realtime_demand("image_preview_fallback"):
                    return await port.download_data_as_bytes(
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
                client = await self._get_metadata_port().ensure_client_connected(self.shared_state)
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

    async def get_video_preview_bytes(self, map_id: int, *, _allow_repair: bool = True) -> Optional[bytes]:
        """Resolve Animated WebP video preview bytes from Tier-2 disk cache or Telegram without full-file fallback."""
        try:
            info = await asyncio.to_thread(self._get_file_preview_info_sync, map_id)
            if not info or not info['preview_msg_id'] or not info['preview_hash']:
                return None

            content_id = int(info['content_id'])
            file_hash = info['file_hash']
            health_svc = self._get_health_service()
            if self.preview_cache:
                cached = await asyncio.to_thread(
                    self.preview_cache.get, content_id, file_hash, ('video_preview',)
                )
                if cached and cached.get('data'):
                    cached_bytes = bytes(cached['data'])
                    if self._is_webp_bytes(cached_bytes):
                        return cached_bytes
                    if _allow_repair and health_svc is not None:
                        await health_svc.request_reactive_repair(
                            "video_preview", content_id, reason="cached_video_preview_invalid_webp"
                        )
                        return await self.get_video_preview_bytes(map_id, _allow_repair=False)
                    return None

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
                port = self._get_metadata_port()
                client = await port.ensure_client_connected(self.shared_state)
                if not client:
                    if not download_future.done():
                        download_future.set_result(None)
                    return None

                g_idx, raw_id = utils.decode_global_msg_id(info['preview_msg_id'])
                target_gid = self.shared_state.get_telegram_group_id(g_idx)
                hub = self._get_client_hub()
                if hub is not None:
                    from core_app.infrastructure.telegram.client_hub import ClientPriority

                    data = await self._download_via_hub(
                        hub,
                        source="preview.video_webp",
                        priority=ClientPriority.P2_REALTIME_PREFETCH,
                        group_id=target_gid,
                        raw_ids=[raw_id],
                        crypto_hash=info['preview_hash'],
                        file_id=int(content_id),
                        map_id=int(map_id),
                    )
                else:
                    async with self._realtime_demand("video_preview"):
                        data = await port.download_data_as_bytes(
                            client, target_gid, [raw_id], info['preview_hash']
                        )
                if data and self._is_webp_bytes(bytes(data)):
                    raw_webp = bytes(data)
                    if self.preview_cache:
                        await asyncio.to_thread(
                            self.preview_cache.put,
                            content_id,
                            raw_webp,
                            'video_preview',
                            file_hash,
                            len(raw_webp),
                            None,
                            False,
                        )
                    if not download_future.done():
                        download_future.set_result(raw_webp)
                    return raw_webp

                if not download_future.done():
                    download_future.set_result(None)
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

            if _allow_repair and health_svc is not None and callable(
                getattr(health_svc, "request_reactive_repair", None)
            ):
                await health_svc.request_reactive_repair(
                    "video_preview", content_id, reason="video_preview_missing_or_corrupt"
                )
                return await self.get_video_preview_bytes(map_id, _allow_repair=False)
            return None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error fetching video preview bytes: {e}", exc_info=True)
            return None

    def _get_refresh_video_info_sync(self, map_id: int) -> Optional[Dict[str, Any]]:
        """Read active (non-trashed) video coordinates plus Shared Zone membership via port."""
        return self._get_metadata_port().get_refresh_video_info(map_id)

    async def refresh_video_thumbnail(self, map_id: int, stream_url: str) -> Dict[str, Any]:
        """Regenerate a video's static cover at a random 15%-85% timestamp and sync local/cloud thumbs."""
        try:
            port = self._get_metadata_port()
            info = await asyncio.to_thread(self._get_refresh_video_info_sync, int(map_id))
            if not info:
                return {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}

            ext = os.path.splitext(str(info.get('name') or ''))[1].lower()
            size = int(info.get('size') or 0)
            if ext not in VIDEO_THUMBNAIL_EXTENSIONS or size <= 0:
                return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}
            if info.get('in_shared_zone'):
                return {"success": False, "error_code": ErrorCode.INVALID_OPERATION}

            pack_publisher = getattr(self, "pack_publisher", None)
            if pack_publisher is None and self.shared_state.metadata_manager is None:
                return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

            client = await port.ensure_client_connected(self.shared_state)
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
                if pack_publisher is not None:
                    persisted = await pack_publisher.publish_thumbnails(
                        client, {content_id: thumb_bytes}, sync_cloud_db=True
                    )
                    synced = content_id in persisted
                else:
                    metadata_manager = self.shared_state.metadata_manager
                    if metadata_manager is None:
                        _rollback_local_thumb_sync()
                        return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
                    synced = await metadata_manager.update_folder_thumbnails(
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

            if pack_publisher is None and int(info.get('has_thumb') or 0) == 0:
                await asyncio.to_thread(port.mark_file_has_thumb, content_id)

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
        port = self._get_metadata_port()
        client = await port.ensure_client_connected(self.shared_state)
        if not client:
            raise ConnectionError("Client not connected")

        forward_key = await asyncio.to_thread(port.get_file_forward_key, content_id)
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
        hub = self._get_client_hub()
        if hub is not None:
            from core_app.infrastructure.telegram.client_hub import ClientPriority

            for target_gid, raw_ids in groups_batches:
                data_part = await self._download_via_hub(
                    hub,
                    source="preview.full_file",
                    priority=ClientPriority.P1_INTERACTIVE_UI,
                    group_id=target_gid,
                    raw_ids=raw_ids,
                    crypto_hash=file_hash,
                    file_id=int(content_id),
                )
                if data_part is None:
                    logger.error(f"download_full_file: download failed for group={target_gid}, content_id={content_id}")
                    raise RuntimeError(f"Download failed for content_id={content_id}")
                final_bytes.extend(data_part)
        else:
            async with self._realtime_demand("full_file_preview"):
                for target_gid, raw_ids in groups_batches:
                    data_part = await port.download_data_as_bytes(
                        client, target_gid, raw_ids, file_hash
                    )
                    if data_part is None:
                        logger.error(f"download_full_file: download failed for group={target_gid}, content_id={content_id}")
                        raise RuntimeError(f"Download failed for content_id={content_id}")
                    final_bytes.extend(data_part)

        return bytes(final_bytes)

    async def get_file_info(self, map_id: int) -> dict:
        """Resolve content_id, size, hash, and filename for an active (non-trashed) file_folder_map row."""
        info = await asyncio.to_thread(self._get_metadata_port().get_active_file_info, map_id)
        if not info:
            raise FileNotFoundError(f"File map_id={map_id} not found")
        return info

    async def get_file_extended_details(self, map_id: int) -> Dict[str, Any]:
        """Fetch extra media/document metadata stored inside the Telegram map JSON."""
        try:
            port = self._get_metadata_port()
            row = await asyncio.to_thread(port.get_file_map_msg_info, map_id)
            if not row or not row['map_msg_id']:
                return {"success": False}

            client = await port.ensure_client_connected(self.shared_state)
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
        """Evict idle image, text, and thumbnail entries from in-memory caches after inactivity."""
        evicted = 0
        if getattr(self, 'previewer', None) and hasattr(self.previewer, 'evict_idle'):
            evicted += self.previewer.evict_idle(max_idle_seconds)
        if getattr(self, 'text_previewer', None) and hasattr(self.text_previewer, 'evict_idle'):
            evicted += self.text_previewer.evict_idle(max_idle_seconds)
        if self.preview_cache and hasattr(self.preview_cache, 'evict_idle_thumbnail_memory'):
            evicted += self.preview_cache.evict_idle_thumbnail_memory(max_idle_seconds)
        return evicted

    def clear_memory_caches(self) -> None:
        """Release all in-memory preview and thumbnail caches on logout or shutdown."""
        if getattr(self, 'previewer', None):
            self.previewer.clear_cache()
        if getattr(self, 'text_previewer', None):
            self.text_previewer.clear_cache()
        if self.preview_cache and hasattr(self.preview_cache, 'clear_thumbnail_memory_cache'):
            self.preview_cache.clear_thumbnail_memory_cache()
