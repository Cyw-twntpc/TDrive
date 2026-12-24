"""Upload thumbnail and preview generation, upload, and batched finalization."""

import asyncio
import logging
import os
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from core_app.application.file_system.thumbnail.video_generator import VideoThumbnailGenerator
from core_app.application.preview.image.viewer import ImagePreviewer
from core_app.migrations import IMAGE_THUMBNAIL_EXTENSIONS, VIDEO_THUMBNAIL_EXTENSIONS

logger = logging.getLogger(__name__)


def _facade():
    from core_app.application.transfer.strategies import upload_strategy

    return upload_strategy


class UploadPreviewsMixin:
    """Mixin handling thumbnail/preview generation, cloud upload, and finalization."""

    if TYPE_CHECKING:
        context: Any

    @staticmethod
    def _encode_external_thumbnail(raw_bytes: bytes) -> Optional[bytes]:
        """Validate and normalize external source thumbnail bytes into a bounded JPEG thumbnail."""
        if not raw_bytes:
            return None
        import io
        from PIL import Image

        try:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                img = img.convert("RGB")
                img.thumbnail((480, 480), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                img.save(out, format="JPEG", quality=80, optimize=True)
                return out.getvalue()
        except Exception as exc:
            logger.debug(f"Invalid external thumbnail bytes ignored: {exc}")
            return None

    async def _generate_upload_previews(
        self,
        file_path: str,
        external_thumb_bytes: bytes | None = None,
        external_only: bool = False,
    ):
        """Prepare thumbnail bytes, inline preview bytes, or background PDF preview task by extension."""
        loop = asyncio.get_running_loop()
        ext = os.path.splitext(file_path)[1].lower()
        if external_thumb_bytes:
            encoded_thumb = await loop.run_in_executor(None, self._encode_external_thumbnail, external_thumb_bytes)
            if encoded_thumb:
                if not external_only and ext in VIDEO_THUMBNAIL_EXTENSIONS and file_path and os.path.isfile(file_path):
                    preview_webp: Optional[bytes] = None
                    fallback_thumb: Optional[bytes] = None
                    try:
                        fallback_thumb, preview_webp = await loop.run_in_executor(
                            None, VideoThumbnailGenerator.generate_with_preview, file_path
                        )
                    except Exception as exc:
                        logger.warning(
                            "Failed generating Animated WebP preview alongside external thumbnail for %s: %s",
                            file_path,
                            exc,
                        )
                        preview_webp = None
                    return encoded_thumb or fallback_thumb, preview_webp, None
                return encoded_thumb, None, None
        if external_only:
            return None, None, None
        if ext in IMAGE_THUMBNAIL_EXTENSIONS:
            thumb_bytes, preview_bytes = await loop.run_in_executor(
                None, lambda p: ImagePreviewer.generate_preview_and_thumbnail(p)[::-1], file_path
            )
            return thumb_bytes, preview_bytes, None
        if ext in VIDEO_THUMBNAIL_EXTENSIONS:
            thumb_bytes, preview_webp_bytes = await loop.run_in_executor(
                None, VideoThumbnailGenerator.generate_with_preview, file_path
            )
            return thumb_bytes, preview_webp_bytes, None
        if ext == '.pdf':
            doc_preview_task = asyncio.create_task(self._generate_pdf_preview_async(file_path, ext))
            return None, None, doc_preview_task
        return None, None, None

    async def _upload_preview_payload(
        self, client, sub_task_id: str, payload_bytes: bytes, hidden_progress_fn: Callable, label: str
    ) -> tuple[Optional[int], Optional[str]]:
        """Hash, encrypt-upload, and persist a preview asset message ID for an upload task."""
        mod = _facade()
        loop = asyncio.get_running_loop()
        preview_hash = await loop.run_in_executor(None, mod.crypto_handler.hash_bytes, payload_bytes)
        upload_group_index, target_upload_group_id = mod.utils.get_upload_target(
            self.context.shared_state, self.context.shared_state.group_id
        )
        logger.debug(f"Upload {label}: target_group={target_upload_group_id} (idx={upload_group_index})")
        preview_upload_info = await mod.telegram_comms.upload_data_as_file(
            client, target_upload_group_id, payload_bytes, preview_hash,
            progress_callback=hidden_progress_fn
        )
        preview_msg_id = None
        if preview_upload_info:
            raw_preview_msg_id = preview_upload_info[0][1]
            preview_msg_id = mod.utils.encode_global_msg_id(upload_group_index, raw_preview_msg_id)
            logger.debug(f"Upload {label}: encoded preview_msg_id -> global_id={preview_msg_id}")
            self.context.shared_state.current_group_msg_count += len(preview_upload_info)
            await mod.telegram_comms.check_and_rotate_group_if_needed(self.context.shared_state)
            await self.context.controller.set_preview_msg_id_async(sub_task_id, preview_msg_id)
        return preview_msg_id, preview_hash

    async def _finalize_doc_preview(
        self,
        client,
        sub_task_id: str,
        file_path: str,
        doc_preview_task,
        make_hidden_progress: Callable,
        thumb_bytes,
        preview_msg_id,
        preview_hash,
    ):
        """Await deferred document preview generation and upload its PDF preview if produced."""
        if not doc_preview_task:
            return thumb_bytes, preview_msg_id, preview_hash
        preview_result = None
        try:
            preview_result = await doc_preview_task
        except Exception as exc:
            logger.warning(f"Document preview failed for {file_path}: {exc}")
        if preview_result:
            preview_pdf_bytes, doc_thumb_bytes, _source_hash = preview_result
            thumb_bytes = doc_thumb_bytes
            if preview_pdf_bytes:
                preview_msg_id, preview_hash = await self._upload_preview_payload(
                    client, sub_task_id, preview_pdf_bytes, make_hidden_progress(), "doc_preview"
                )
        return thumb_bytes, preview_msg_id, preview_hash

    async def _finalize_thumbnails(self, client, main_task_id: str):
        """Persist queued thumbnails for a single upload task into target folders."""
        try:
            loop = asyncio.get_running_loop()
            logger.debug(f"Processing thumbnails for task {main_task_id}...")
            thumbs = await loop.run_in_executor(
                None, self.context.controller.queue_repo.get_task_thumbnails, main_task_id
            )

            if thumbs:
                thumbs_by_folder: Dict[int, Dict[int, bytes]] = defaultdict(dict)
                for item in thumbs:
                    thumbs_by_folder[item['target_folder_id']][item['file_id']] = item['thumbnail_blob']

                for f_id, new_thumbs_map in thumbs_by_folder.items():
                    await self.context.metadata_manager.update_folder_thumbnails(
                        client,
                        self.context.shared_state.group_id,
                        f_id,
                        new_thumbs_map,
                        self.context.thumb_manager,
                    )

                await loop.run_in_executor(
                    None, self.context.controller.queue_repo.delete_task_thumbnails, main_task_id
                )

        except Exception as e:
            logger.error(f"Error during thumbnail DB sync for task {main_task_id}: {e}", exc_info=True)

    async def _finalize_thumbnails_batch(self, client, main_task_ids: List[str]) -> None:
        """Merge pending thumbnails across tasks by target folder and update folders concurrently."""
        if not main_task_ids:
            return
        try:
            loop = asyncio.get_running_loop()

            def _load_all_thumbs():
                loaded: list[tuple[str, list[dict]]] = []
                for tid in main_task_ids:
                    rows = self.context.controller.queue_repo.get_task_thumbnails(tid)
                    if rows:
                        loaded.append((tid, rows))
                return loaded

            task_thumbs = await loop.run_in_executor(None, _load_all_thumbs)
            if not task_thumbs:
                return

            thumbs_by_folder: Dict[int, Dict[int, bytes]] = defaultdict(dict)
            folders_by_task: Dict[str, set[int]] = {}
            for tid, rows in task_thumbs:
                folder_set: set[int] = set()
                for item in rows:
                    f_id = item['target_folder_id']
                    thumbs_by_folder[f_id][item['file_id']] = item['thumbnail_blob']
                    folder_set.add(f_id)
                folders_by_task[tid] = folder_set

            sem = asyncio.Semaphore(4)

            async def _update_folder(f_id: int, new_thumbs_map: dict):
                async with sem:
                    await self.context.metadata_manager.update_folder_thumbnails(
                        client,
                        self.context.shared_state.group_id,
                        f_id,
                        new_thumbs_map,
                        self.context.thumb_manager,
                    )

            folder_items = list(thumbs_by_folder.items())
            results = await asyncio.gather(
                *(_update_folder(f_id, tmap) for f_id, tmap in folder_items),
                return_exceptions=True,
            )
            failed_folders: set[int] = set()
            for (f_id, _), res in zip(folder_items, results):
                if isinstance(res, BaseException):
                    failed_folders.add(f_id)
                    logger.error(f"Error updating folder thumbnails for folder {f_id}: {res}")

            succeeded_task_ids = [
                tid for tid, f_ids in folders_by_task.items() if f_ids.isdisjoint(failed_folders)
            ]
            if succeeded_task_ids:
                def _delete_succeeded():
                    for tid in succeeded_task_ids:
                        self.context.controller.queue_repo.delete_task_thumbnails(tid)

                await loop.run_in_executor(None, _delete_succeeded)
        except Exception as e:
            logger.error(f"Error during batched thumbnail DB sync: {e}", exc_info=True)

    @staticmethod
    async def _generate_pdf_preview_async(file_path: str, ext: str):
        """Generate a PDF preview asynchronously in the default executor."""
        from core_app.application.preview.document.viewer import generate_pdf_preview

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, generate_pdf_preview, file_path, ext)
