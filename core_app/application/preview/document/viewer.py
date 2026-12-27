import asyncio
import logging
import os
import shutil
import threading
from pathlib import Path
from typing import cast

from core_app.core import crypto_handler
from core_app.core import utils
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.telegram.telegram_comms import download_data_as_bytes, upload_data_as_file

logger = logging.getLogger(__name__)

EXTENSIONS = {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx', '.odt', '.ods', '.odp'}
_SOFFICE_SEM = threading.Semaphore(2)
SOFFICE_TIMEOUT_SECONDS = 90


def generate_pdf_preview(file_path: str, ext: str, include_source_hash: bool = True) -> tuple:
    """Generate 10-page PDF preview + WebP thumbnail from a document file.
    Returns (preview_pdf_bytes, thumbnail_webp_bytes, source_hash).
    If file size < 8MB, preview_pdf_bytes will be None to signal bypass."""
    import io

    import fitz
    from PIL import Image
    
    doc = None
    try:
        is_small = os.path.getsize(file_path) < 8 * 1024 * 1024
        
        doc = fitz.open(file_path)
        needs_pass = getattr(doc, "needs_pass", False)
        if isinstance(needs_pass, (bool, int)) and bool(needs_pass):
            raise ValueError("PDF is password-protected.")
        if len(doc) == 0:
            raise ValueError("PDF document has no pages.")

        preview_bytes = None
        if not is_small:
            if len(doc) > 10:
                doc.select(list(range(10)))
            preview_bytes = doc.tobytes(garbage=3, clean=True, deflate=True)

        page = doc.load_page(0)
        raw_width = getattr(page.rect, "width", 0)
        page_width = raw_width if isinstance(raw_width, (int, float)) and raw_width > 0 else 400.0
        scale = 400.0 / page_width
        mat = fitz.Matrix(scale, scale)
        pix = page.get_pixmap(matrix=mat)
        if pix.n == 4:
            rgba_img = Image.frombytes("RGBA", (pix.width, pix.height), pix.samples)
            rgb_img = Image.new("RGB", rgba_img.size, (255, 255, 255))
            rgb_img.paste(rgba_img, mask=rgba_img.split()[3])
        elif pix.n == 1:
            rgb_img = Image.frombytes("L", (pix.width, pix.height), pix.samples).convert("RGB")
        else:
            rgb_img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        out = io.BytesIO()
        rgb_img.save(out, format="WEBP", quality=75, method=4)
        thumb_bytes = out.getvalue()
        
        source_hash = crypto_handler.hash_data(file_path) if include_source_hash else ""

        return preview_bytes, thumb_bytes, source_hash
    finally:
        if doc is not None:
            doc.close()


class DocumentPreviewer:
    @staticmethod
    def _extract_cached_bytes(cached_or_bytes) -> bytes:
        import gzip
        if isinstance(cached_or_bytes, dict):
            raw = cached_or_bytes["data"]
            if not cached_or_bytes.get("decoded") and cached_or_bytes.get("is_compressed", True):
                raw = gzip.decompress(raw)
            return raw
        return gzip.decompress(cached_or_bytes)

    @staticmethod
    async def get_preview_bytes(map_id: int, file_service, full: bool = False) -> tuple[bytes, bool, str]:
        """Resolve raw PDF bytes (preview or full) without base64 encoding."""
        file_info = await file_service._get_file_info(map_id)
        allowed = ('document_full',) if full else ('document_preview', 'document_full')
        cached = await asyncio.to_thread(
            DocumentPreviewer._read_cache,
            file_service,
            file_info['content_id'],
            file_info['file_hash'],
            allowed,
        )
        if cached:
            raw_pdf = await asyncio.to_thread(DocumentPreviewer._extract_cached_bytes, cached)
            return raw_pdf, (cached['content_type'] == 'document_full'), file_info['name']

        res = await (DocumentPreviewer.load_full(map_id, file_service, _skip_cache_check=True) if full else DocumentPreviewer.get_preview(map_id, file_service))
        cached_after = await asyncio.to_thread(
            DocumentPreviewer._read_cache,
            file_service,
            file_info['content_id'],
            file_info['file_hash'],
            allowed,
        )
        if cached_after:
            raw_pdf = await asyncio.to_thread(DocumentPreviewer._extract_cached_bytes, cached_after)
            return raw_pdf, bool(res.get('is_full', full)), file_info['name']
        import base64
        return base64.b64decode(res['base64_data']), bool(res.get('is_full', full)), res.get('file_name', file_info['name'])

    @staticmethod
    def _decode_cache(cached_or_bytes):
        import base64
        return base64.b64encode(DocumentPreviewer._extract_cached_bytes(cached_or_bytes)).decode("utf-8")

    @staticmethod
    def _process_pdf_preview(original_bytes: bytes, ext: str):
        import tempfile
        fd, tmp_path = tempfile.mkstemp(suffix=ext)
        with os.fdopen(fd, 'wb') as f:
            f.write(original_bytes)
        try:
            try:
                return generate_pdf_preview(tmp_path, ext, include_source_hash=False)
            except TypeError:
                return generate_pdf_preview(tmp_path, ext)
        finally:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)

    @staticmethod
    def _process_full_document(original_bytes: bytes, ext: str):
        import subprocess
        import sys
        import tempfile
        from core_app.core.utils import ensure_extracted

        work_dir = tempfile.mkdtemp(prefix="tdrive_doc_")
        tmp_path = os.path.join(work_dir, f"input{ext}")
        profile_dir = os.path.join(work_dir, "lo_profile")
        os.makedirs(profile_dir, exist_ok=True)
        with open(tmp_path, 'wb') as f:
            f.write(original_bytes)
        try:
            soffice = ensure_extracted('LibreOffice')
            soffice_exe = os.path.join(soffice, 'App', 'libreoffice', 'program', 'soffice.exe')
            outdir = work_dir
            user_install_arg = f"-env:UserInstallation={Path(profile_dir).as_uri()}"
            creationflags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
            with _SOFFICE_SEM:
                proc = subprocess.Popen(
                    [soffice_exe, user_install_arg, '--headless', '--convert-to', 'pdf',
                     '--outdir', outdir, tmp_path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    creationflags=creationflags,
                )
                try:
                    _stdout_data, stderr_data = proc.communicate(timeout=SOFFICE_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired as exc:
                    if sys.platform.startswith('win'):
                        subprocess.run(
                            ['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            check=False,
                            creationflags=creationflags,
                        )
                    proc.kill()
                    proc.communicate()
                    logger.warning("LibreOffice conversion timed out after %ss for %s", SOFFICE_TIMEOUT_SECONDS, ext)
                    raise TimeoutError(f"LibreOffice conversion timed out after {SOFFICE_TIMEOUT_SECONDS}s") from exc
                if proc.returncode != 0:
                    err_detail = (stderr_data or b"").decode("utf-8", errors="replace").strip()
                    logger.error("LibreOffice conversion failed (%s): %s", ext, err_detail or f"exit={proc.returncode}")
                    raise RuntimeError(f"LibreOffice conversion failed: {err_detail or f'exit={proc.returncode}'}")
            base_name = os.path.splitext(os.path.basename(tmp_path))[0]
            pdf_path = os.path.join(outdir, f"{base_name}.pdf")
            if not os.path.isfile(pdf_path) or os.path.getsize(pdf_path) <= 0:
                raise RuntimeError("LibreOffice did not produce a valid PDF output.")
            with open(pdf_path, 'rb') as f:
                return f.read()
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    @staticmethod
    def _read_cache(file_service, content_id: int, expected_hash: str, allowed_types: tuple[str, ...]):
        """Read document cache entry while guarding None preview_cache and validating source_hash."""
        preview_cache = getattr(file_service, 'preview_cache', None)
        if not preview_cache:
            return None
        try:
            cached = preview_cache.get(
                content_id, expected_hash=expected_hash, expected_types=allowed_types
            )
        except TypeError:
            cached = preview_cache.get(content_id)
        if not cached:
            return None
        cached_hash = cached.get('source_hash')
        if cached_hash and expected_hash and cached_hash != expected_hash:
            preview_cache.delete(content_id)
            return None
        if cached.get('content_type') not in allowed_types:
            return None
        return cached

    @staticmethod
    async def get_preview(map_id: int, file_service) -> dict:
        logger.debug(f"DocumentPreviewer.get_preview: map_id={map_id}")
        file_info = await file_service._get_file_info(map_id)

        cached = await asyncio.to_thread(
            DocumentPreviewer._read_cache,
            file_service,
            file_info['content_id'],
            file_info['file_hash'],
            ('document_preview', 'document_full'),
        )
        if cached:
            logger.debug(f"DocumentPreviewer.get_preview: cache hit for content_id={file_info['content_id']}")
            base64_data = await asyncio.to_thread(DocumentPreviewer._decode_cache, cached)
            return {'base64_data': base64_data, 'is_full': cached['content_type'] == 'document_full',
                    'file_name': file_info['name']}

        ext = os.path.splitext(file_info['name'])[1].lower()
        if ext != '.pdf' or file_info['size'] < 8 * 1024 * 1024:
            logger.debug(f"DocumentPreviewer.get_preview: ext={ext} or size < 8MB, delegating to load_full")
            return await DocumentPreviewer.load_full(map_id, file_service, _skip_cache_check=True)

        active_map = getattr(file_service, '_active_doc_downloads', None)
        dedup_key = (file_info['content_id'], 'preview')
        while isinstance(active_map, dict) and dedup_key in active_map:
            existing_fut = active_map[dedup_key]
            try:
                shared_res = await existing_fut
                return {**shared_res, 'file_name': file_info['name']}
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"In-flight document download wait failed for {dedup_key}: {e}")
                if getattr(existing_fut, 'done', lambda: True)():
                    break

        download_future = None
        if isinstance(active_map, dict):
            download_future = asyncio.get_running_loop().create_future()
            download_future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            active_map[dedup_key] = download_future

        try:
            client = await file_service._ensure_client()
            if not client:
                raise ConnectionError("Telegram client not connected.")
            row = await asyncio.to_thread(DocumentPreviewer._get_preview_msg_id, map_id)
            preview_existed = row and row[0] is not None

            pdf_bytes = None
            if preview_existed:
                g_idx, raw_id = utils.decode_global_msg_id(row[0])
                logger.debug(f"DocumentPreviewer.get_preview: decoded existing preview -> group_index={g_idx}, raw_msg_id={raw_id}")
                target_gid = file_service.shared_state.get_telegram_group_id(g_idx)
                pdf_bytes = await download_data_as_bytes(
                    client, target_gid,
                    [raw_id], row[1]
                )
                if not pdf_bytes:
                    logger.warning(f"DocumentPreviewer.get_preview: stored preview download empty for map_id={map_id}, falling back to original")
                    preview_existed = False

            if not preview_existed:
                logger.debug("DocumentPreviewer.get_preview: no preview exists, generating from original file")
                original_bytes = await file_service._download_full_file(
                    file_info['content_id'], file_info['size'], file_info['file_hash']
                )
                if not original_bytes:
                    logger.error(f"DocumentPreviewer.get_preview: downloaded file is empty for map_id={map_id}")
                    raise ValueError("Downloaded file is empty or missing.")
                ext = os.path.splitext(file_info['name'])[1]
                preview_10p_bytes, thumb_bytes, _source_hash = await asyncio.to_thread(DocumentPreviewer._process_pdf_preview, original_bytes, ext)

                async def _persist_generated_assets() -> None:
                    try:
                        if preview_10p_bytes:
                            preview_hash = await asyncio.to_thread(crypto_handler.hash_bytes, preview_10p_bytes)
                            upload_group_index, active_gid = utils.get_upload_target(
                                file_service.shared_state, file_service.shared_state.group_id
                            )
                            logger.debug(
                                f"DocumentPreviewer.get_preview: uploading generated preview to active group {upload_group_index}"
                            )
                            preview_upload_info = await upload_data_as_file(
                                client, cast(int, active_gid), preview_10p_bytes, preview_hash
                            )
                            if preview_upload_info:
                                raw_preview_msg_id = preview_upload_info[0][1]
                                preview_msg_id = utils.encode_global_msg_id(upload_group_index, raw_preview_msg_id)
                                logger.debug(
                                    f"DocumentPreviewer.get_preview: encoded preview_msg_id -> global_id={preview_msg_id}"
                                )
                                content_id = file_info['content_id']
                                def _update_preview():
                                    db = DatabaseConnection()
                                    FileRepository(db).update_file_preview_info(content_id, preview_msg_id, preview_hash)
                                await asyncio.to_thread(_update_preview)

                        if thumb_bytes and hasattr(file_service, 'thumb_manager') and file_service.thumb_manager:
                            await asyncio.to_thread(
                                file_service.thumb_manager.save_thumbnails,
                                {file_info['content_id']: thumb_bytes}
                            )
                    except Exception as bg_exc:
                        logger.warning(f"Background preview asset upload failed for map_id={map_id}: {bg_exc}", exc_info=True)

                shared_state = getattr(file_service, 'shared_state', None)
                if shared_state is not None and callable(getattr(type(shared_state), 'create_background_task', None)):
                    shared_state.create_background_task(_persist_generated_assets())
                else:
                    await _persist_generated_assets()

                # Since full original bytes were already downloaded, cache and return them directly
                # to prevent re-downloading on "Load Full Document" and false 10-page banners.
                if getattr(file_service, 'preview_cache', None):
                    logger.debug(f"DocumentPreviewer.get_preview: saving full document to cache for content_id={file_info['content_id']}")
                    await asyncio.to_thread(
                        file_service.preview_cache.put,
                        file_info['content_id'], original_bytes, 'document_full',
                        file_info['file_hash'], len(original_bytes), None, False
                    )

                base64_data = await asyncio.to_thread(lambda b: __import__('base64').b64encode(b).decode('utf-8'), original_bytes)
                result = {'base64_data': base64_data, 'is_full': True, 'file_name': file_info['name']}
                if download_future is not None and not download_future.done():
                    download_future.set_result(result)
                return result

            if getattr(file_service, 'preview_cache', None):
                logger.debug(f"DocumentPreviewer.get_preview: saving to cache for content_id={file_info['content_id']}")
                await asyncio.to_thread(
                    file_service.preview_cache.put,
                    file_info['content_id'], pdf_bytes, 'document_preview',
                    file_info['file_hash'], len(cast(bytes, pdf_bytes)), None, False
                )

            base64_data = await asyncio.to_thread(lambda b: __import__('base64').b64encode(b).decode('utf-8'), pdf_bytes)
            result = {'base64_data': base64_data, 'is_full': False, 'file_name': file_info['name']}
            if download_future is not None and not download_future.done():
                download_future.set_result(result)
            return result
        except asyncio.CancelledError:
            if download_future is not None and not download_future.done():
                download_future.set_exception(RuntimeError(f"In-flight document preview cancelled for {dedup_key}"))
            raise
        except Exception as exc:
            if download_future is not None and not download_future.done():
                download_future.set_exception(exc)
            raise
        finally:
            if isinstance(active_map, dict) and active_map.get(dedup_key) is download_future:
                active_map.pop(dedup_key, None)

    @staticmethod
    async def load_full(map_id: int, file_service, _skip_cache_check: bool = False) -> dict:
        logger.debug(f"DocumentPreviewer.load_full: map_id={map_id}")
        file_info = await file_service._get_file_info(map_id)

        if not _skip_cache_check:
            cached = await asyncio.to_thread(
                DocumentPreviewer._read_cache,
                file_service,
                file_info['content_id'],
                file_info['file_hash'],
                ('document_full',),
            )
            if cached:
                logger.debug(f"DocumentPreviewer.load_full: cache hit for content_id={file_info['content_id']}")
                base64_data = await asyncio.to_thread(DocumentPreviewer._decode_cache, cached)
                return {'base64_data': base64_data, 'is_full': True, 'file_name': file_info['name']}

        active_map = getattr(file_service, '_active_doc_downloads', None)
        dedup_key = (file_info['content_id'], 'full')
        while isinstance(active_map, dict) and dedup_key in active_map:
            existing_fut = active_map[dedup_key]
            try:
                shared_res = await existing_fut
                return {**shared_res, 'file_name': file_info['name']}
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"In-flight document download wait failed for {dedup_key}: {e}")
                if getattr(existing_fut, 'done', lambda: True)():
                    break

        download_future = None
        if isinstance(active_map, dict):
            download_future = asyncio.get_running_loop().create_future()
            download_future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            active_map[dedup_key] = download_future

        try:
            client = await file_service._ensure_client()
            if not client:
                raise ConnectionError("Telegram client not connected.")
            original_bytes = await file_service._download_full_file(
                file_info['content_id'], file_info['size'], file_info['file_hash']
            )
            if not original_bytes:
                logger.error(f"DocumentPreviewer.load_full: downloaded file is empty for map_id={map_id}")
                raise ValueError("Downloaded file is empty or missing.")

            ext = os.path.splitext(file_info['name'])[1]
            if ext.lower() == '.pdf':
                full_bytes = original_bytes
            else:
                full_bytes = await asyncio.to_thread(DocumentPreviewer._process_full_document, original_bytes, ext)

            if getattr(file_service, 'preview_cache', None):
                await asyncio.to_thread(
                    file_service.preview_cache.put,
                    file_info['content_id'], full_bytes, 'document_full',
                    file_info['file_hash'], len(full_bytes), None, False
                )

            base64_data = await asyncio.to_thread(lambda b: __import__('base64').b64encode(b).decode('utf-8'), full_bytes)
            result = {'base64_data': base64_data, 'is_full': True, 'file_name': file_info['name']}
            if download_future is not None and not download_future.done():
                download_future.set_result(result)
            return result
        except asyncio.CancelledError:
            if download_future is not None and not download_future.done():
                download_future.set_exception(RuntimeError(f"In-flight document download cancelled for {dedup_key}"))
            raise
        except Exception as exc:
            if download_future is not None and not download_future.done():
                download_future.set_exception(exc)
            raise
        finally:
            if isinstance(active_map, dict) and active_map.get(dedup_key) is download_future:
                active_map.pop(dedup_key, None)

    @staticmethod
    def _get_preview_msg_id(map_id: int):
        db = DatabaseConnection()
        with db.locked_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                'SELECT f.preview_msg_id, f.preview_hash FROM file_folder_map m JOIN files f ON m.file_id = f.id WHERE m.id = ?',
                (map_id,)
            )
            return cur.fetchone()
