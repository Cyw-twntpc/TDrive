"""Immutable WebP thumbnail pack publisher (Telegram upload + main_db metadata)."""

import asyncio
import inspect
import logging
from typing import Any, Callable, Mapping, Optional, Sequence

from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.core import utils
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.telegram import telegram_comms

from . import pack_codec

logger = logging.getLogger(__name__)


def _validate_and_slice_thumbs(
    thumbs_by_file_id: Mapping[int, bytes], max_pack_bytes: int
) -> tuple[dict[int, bytes], list[pack_codec.BuiltPack]]:
    """Synchronously validate thumbnail blobs and slice them into <=max_pack_bytes TDTP packs."""
    valid_thumbs: dict[int, bytes] = {}
    for raw_fid, blob in thumbs_by_file_id.items():
        try:
            fid = int(raw_fid)
        except (TypeError, ValueError):
            continue
        if fid <= 0 or not blob:
            continue
        raw = bytes(blob)
        if not pack_codec.validate_thumbnail_bytes(raw):
            logger.warning("Skipping invalid thumbnail bytes for file_id=%s", fid)
            continue
        valid_thumbs[fid] = raw
    if not valid_thumbs:
        return {}, []
    packs = pack_codec.slice_packs(valid_thumbs, max_pack_bytes=max_pack_bytes)
    return valid_thumbs, packs


class ThumbnailPackPublisher:
    """Publishes validated thumbnail bytes into immutable <=1 MB TDTP packs on Telegram."""

    def __init__(
        self,
        main_db: DatabaseConnection,
        preview_cache: PreviewCacheManager,
        shared_state: Any,
        health_notifier: Optional[Callable[[Sequence[int]], Any]] = None,
        *,
        max_pack_bytes: int = pack_codec.MAX_PACK_BYTES,
    ):
        self._main_db = main_db
        self._preview_cache = preview_cache
        self._shared_state = shared_state
        self._health_notifier = health_notifier
        self._max_pack_bytes = int(max_pack_bytes)
        self._buffer: dict[int, bytes] = {}
        self._buffer_bytes: int = 0
        self._buffer_lock = asyncio.Lock()
        self._flush_lock = asyncio.Lock()
        self._flush_timer: Optional[asyncio.Task] = None
        self._stopped: bool = False

    def set_health_notifier(
        self, notifier: Optional[Callable[[Sequence[int]], Any]]
    ) -> None:
        """Register or replace the callback notified when existing packs are overwritten."""
        self._health_notifier = notifier

    async def publish_thumbnails(
        self,
        client: Any,
        thumbs_by_file_id: Mapping[int, bytes],
        *,
        sync_cloud_db: bool = False,
    ) -> dict[int, int]:
        """Validate, pack, upload, and register immutable thumbnail packs.

        Returns {file_id: pack_global_msg_id} for packs committed before any failure.
        """
        if not thumbs_by_file_id:
            return {}
        valid_thumbs, packs = await asyncio.to_thread(
            _validate_and_slice_thumbs, dict(thumbs_by_file_id), self._max_pack_bytes
        )
        if not valid_thumbs or not packs:
            return {}

        file_repo = FileRepository(self._main_db)
        result: dict[int, int] = {}
        overwritten_pack_ids: list[int] = []
        seen_overwritten: set[int] = set()
        shared_state = self._shared_state

        for pack in packs:
            group_index, target_gid = utils.get_upload_target(
                shared_state, getattr(shared_state, "group_id", None)
            )
            if client is None or not target_gid:
                logger.warning(
                    "Thumbnail pack upload skipped: missing client or target group (gid=%s).",
                    target_gid,
                )
                break
            try:
                from core_app.infrastructure.telegram.client_hub import (
                    ClientPriority,
                    TelegramClientHub,
                    ThrottleLane,
                )

                raw_hub = getattr(shared_state, "client_hub", None)
                client_hub = raw_hub if isinstance(raw_hub, TelegramClientHub) else None
                if client_hub is not None:
                    async with client_hub.acquire_slot(
                        client,
                        priority=ClientPriority.P3_USER_TRANSFER,
                        source="thumbnail.pack_publish",
                        throttle_lane=ThrottleLane.UPLOAD,
                        trigger_bg_throttle=False,
                    ):
                        upload_info = await telegram_comms.upload_data_as_file(
                            client, target_gid, pack.payload, pack.pack_hash
                        )
                else:
                    upload_info = await telegram_comms.upload_data_as_file(
                        client, target_gid, pack.payload, pack.pack_hash
                    )
                if not upload_info:
                    logger.warning("Thumbnail pack upload returned no message info; stopping batch.")
                    break
                raw_msg_id = int(upload_info[0][1])
                if client_hub is not None:
                    client_hub.record_uploaded_message(int(target_gid), raw_msg_id, client)
                global_msg_id = utils.encode_global_msg_id(group_index, raw_msg_id)
                shared_state.current_group_msg_count += len(upload_info)
                await telegram_comms.check_and_rotate_group_if_needed(shared_state)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "Thumbnail pack upload failed (%d entries, %d bytes): %s",
                    pack.total_entries,
                    pack.total_bytes,
                    exc,
                )
                break

            spans = {fid: (span.offset, span.length) for fid, span in pack.spans.items()}
            try:
                old_pack_ids = await asyncio.to_thread(
                    file_repo.register_thumb_pack,
                    global_msg_id,
                    pack.pack_hash,
                    pack.total_entries,
                    pack.total_bytes,
                    spans,
                )
            except Exception as exc:
                logger.error(
                    "Failed persisting thumb pack metadata for msg_id=%s: %s",
                    global_msg_id,
                    exc,
                )
                break

            for old_id in old_pack_ids or []:
                if int(old_id) not in seen_overwritten:
                    seen_overwritten.add(int(old_id))
                    overwritten_pack_ids.append(int(old_id))

            pack_blobs = {fid: valid_thumbs[fid] for fid in spans if fid in valid_thumbs}
            if pack_blobs:
                try:
                    await asyncio.to_thread(
                        self._preview_cache.put_thumbnails_batch,
                        pack_blobs,
                        pack_msg_id=global_msg_id,
                    )
                except Exception as exc:
                    logger.debug("Local thumbnail cache warm-up failed for pack %s: %s", global_msg_id, exc)
            for fid in spans:
                result[fid] = global_msg_id

        if overwritten_pack_ids and callable(self._health_notifier):
            try:
                maybe = self._health_notifier(overwritten_pack_ids)
                if inspect.isawaitable(maybe):
                    await maybe
            except Exception as exc:
                logger.debug("Health notifier invocation failed after pack publish: %s", exc)

        if sync_cloud_db and result:
            metadata_manager = getattr(shared_state, "metadata_manager", None)
            sync_fn = getattr(metadata_manager, "sync_db_to_cloud", None)
            if callable(sync_fn) and client is not None:
                try:
                    synced = await sync_fn(
                        client,
                        getattr(shared_state, "group_id", None),
                        getattr(shared_state, "api_id", None),
                    )
                    if synced is False:
                        logger.warning(
                            "Cloud DB sync after thumbnail pack publish returned False (%d entries).",
                            len(result),
                        )
                except Exception as exc:
                    logger.warning("Cloud DB sync after thumbnail pack publish failed: %s", exc)

        return result

    async def enqueue_buffered_thumbnail(
        self, file_id: int, thumb_bytes: bytes, *, flush_delay_sec: float = 15.0
    ) -> None:
        """Write immediately to local cache and buffer for coalesced pack upload."""
        if not thumb_bytes:
            return
        fid = int(file_id)
        blob = bytes(thumb_bytes)
        try:
            await asyncio.to_thread(self._preview_cache.put_thumbnail, fid, blob)
        except Exception as exc:
            logger.debug("Immediate local thumbnail cache write failed for %s: %s", fid, exc)

        should_flush_now = False
        async with self._buffer_lock:
            self._stopped = False
            if fid in self._buffer:
                self._buffer_bytes -= len(self._buffer[fid])
            self._buffer[fid] = blob
            self._buffer_bytes += len(blob)
            should_flush_now = self._buffer_bytes >= self._max_pack_bytes
            if not should_flush_now:
                self._reschedule_flush_timer_locked(flush_delay_sec)

        if should_flush_now:
            await self.flush_buffer()

    def _reschedule_flush_timer_locked(self, delay_sec: float) -> None:
        """Replace the pending delayed flush task (caller holds _buffer_lock)."""
        if self._flush_timer is not None and not self._flush_timer.done():
            self._flush_timer.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._flush_timer = None
            return
        self._flush_timer = loop.create_task(self._delayed_flush(max(0.0, float(delay_sec))))

    async def _delayed_flush(self, delay_sec: float) -> None:
        try:
            await asyncio.sleep(delay_sec)
            await self.flush_buffer()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Delayed thumbnail pack flush failed: %s", exc)

    async def flush_buffer(
        self,
        client: Optional[Any] = None,
        *,
        retry_delay_sec: float = 30.0,
        sync_cloud_db: bool = False,
    ) -> dict[int, int]:
        """Upload all buffered thumbnails into immutable packs and clear only unchanged entries."""
        if client is None:
            client = getattr(self._shared_state, "client", None)
        async with self._flush_lock:
            async with self._buffer_lock:
                if not self._buffer:
                    return {}
                snapshot = dict(self._buffer)
                timer = self._flush_timer
                self._flush_timer = None
            if timer is not None and timer is not asyncio.current_task() and not timer.done():
                timer.cancel()
            persisted = await self.publish_thumbnails(
                client, snapshot, sync_cloud_db=sync_cloud_db
            )
            async with self._buffer_lock:
                for fid in persisted:
                    # Only clear entries that were not overwritten while the upload was in flight.
                    if self._buffer.get(fid) == snapshot.get(fid):
                        old = self._buffer.pop(fid, None)
                        if old is not None:
                            self._buffer_bytes = max(0, self._buffer_bytes - len(old))
                if not self._buffer:
                    self._buffer_bytes = 0
                elif not self._stopped and retry_delay_sec > 0:
                    # Reschedule retry so entries updated or buffered during failures do not stall.
                    self._reschedule_flush_timer_locked(retry_delay_sec)
            return persisted

    def stop(self) -> None:
        """Cancel any pending delayed flush timer without touching buffered bytes."""
        self._stopped = True
        timer = self._flush_timer
        self._flush_timer = None
        if timer is not None and not timer.done():
            try:
                timer.cancel()
            except Exception:
                pass
