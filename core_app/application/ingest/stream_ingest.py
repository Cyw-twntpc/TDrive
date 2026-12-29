"""Strategy 2 pipeline: unbounded zero-disk HTTP streaming with 8 MB Range chunk-boundary resume."""

import asyncio
import logging
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiohttp

from core_app.application.ingest.proxy_utils import create_aiohttp_session, http_proxy_kwargs
from core_app.application.ingest.url_router import IngestUrlRouter
from core_app.application.transfer.dispatcher import TransferDispatcher
from core_app.core import crypto_handler, utils
from core_app.core.app_info import APP_VERSION
from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
from core_app.infrastructure.local_fs import file_processor as fp
from core_app.infrastructure.local_fs.file_processor import VIDEO_SUBBLOCK_EXTENSIONS
from core_app.infrastructure.local_fs.mp4_faststart import FASTSTART_EXTENSIONS, inspect_mp4_moov_layout
from core_app.migrations import VIDEO_THUMBNAIL_EXTENSIONS

logger = logging.getLogger(__name__)

_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)


def _parse_content_range(header_val: Optional[str]) -> Optional[Tuple[int, int, Optional[int]]]:
    """Parse HTTP Content-Range header into (start, end, total_or_none)."""
    if not header_val:
        return None
    m = _CONTENT_RANGE_RE.match(header_val.strip())
    if not m:
        return None
    start = int(m.group(1))
    end = int(m.group(2))
    total = None if m.group(3) == "*" else int(m.group(3))
    return start, end, total


def _apply_proxy_kwargs(proxy: str) -> Dict[str, Any]:
    return http_proxy_kwargs(proxy)


def _cookies_to_header(cookies: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    if not cookies:
        return None
    pairs = []
    for c in cookies:
        if isinstance(c, dict) and c.get("name"):
            pairs.append(f"{c['name']}={c.get('value', '')}")
    return "; ".join(pairs) if pairs else None


class StreamIngestPipeline:
    """Streams single-track HTTP media directly into encrypted 8 MB Telegram chunks without disk writes."""

    def __init__(
        self,
        shared_state,
        main_db,
        transfer_db,
        upload_strategy,
        metadata_manager,
        session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
        pack_publisher: Optional[Any] = None,
    ):
        self.shared_state = shared_state
        self.main_db = main_db
        self.transfer_db = transfer_db
        self.upload_strategy = upload_strategy
        self.metadata_manager = metadata_manager
        self.pack_publisher: Optional[Any] = pack_publisher
        self.queue_repo = QueueRepository(self.transfer_db)
        self.file_repo = FileRepository(self.main_db)
        self._session_factory = session_factory

    def _create_session(self, proxy: str = "") -> aiohttp.ClientSession:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=20, sock_read=60)
        session, _http_proxy = create_aiohttp_session(
            proxy, timeout=timeout, session_factory=self._session_factory
        )
        return session

    @staticmethod
    def compute_contiguous_completed_prefix(completed_part_nums: set[int]) -> int:
        """Return k >= 0 such that parts 1..k are all present contiguously."""
        k = 0
        while (k + 1) in completed_part_nums:
            k += 1
        return k

    async def preflight(
        self,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        cookies: Optional[List[Dict[str, Any]]] = None,
        proxy: str = "",
        session: Optional[aiohttp.ClientSession] = None,
    ) -> Dict[str, Any]:
        """Inspect remote headers via HEAD (falling back to Range: bytes=0-0) to verify Strategy 2 eligibility."""
        req_headers = dict(headers or {})
        cookie_hdr = _cookies_to_header(cookies)
        if cookie_hdr and "Cookie" not in req_headers:
            req_headers["Cookie"] = cookie_hdr

        owns_session = session is None
        active_session = session if session is not None else self._create_session(proxy=proxy)
        try:
            content_length = 0
            accept_ranges = ""
            etag = ""
            last_modified = ""
            content_type = ""

            try:
                async with active_session.head(
                    url, headers=req_headers, allow_redirects=True, **_apply_proxy_kwargs(proxy)
                ) as resp:
                    if resp.status < 400:
                        content_length = int(resp.headers.get("Content-Length") or 0)
                        accept_ranges = str(resp.headers.get("Accept-Ranges") or "").lower()
                        etag = str(resp.headers.get("ETag") or "")
                        last_modified = str(resp.headers.get("Last-Modified") or "")
                        content_type = str(resp.headers.get("Content-Type") or "")
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                logger.debug("Stream preflight HEAD failed for %s (%s); falling back to Range GET", url, exc)

            if content_length <= 0:
                probe_headers = dict(req_headers)
                probe_headers["Range"] = "bytes=0-0"
                async with active_session.get(
                    url, headers=probe_headers, allow_redirects=True, **_apply_proxy_kwargs(proxy)
                ) as resp:
                    if resp.status == 206:
                        cr_parsed = _parse_content_range(resp.headers.get("Content-Range"))
                        if cr_parsed and cr_parsed[2] is not None:
                            content_length = cr_parsed[2]
                        accept_ranges = "bytes"
                    elif resp.status == 200:
                        content_length = int(resp.headers.get("Content-Length") or 0)
                    etag = etag or str(resp.headers.get("ETag") or "")
                    last_modified = last_modified or str(resp.headers.get("Last-Modified") or "")
                    content_type = content_type or str(resp.headers.get("Content-Type") or "")

            return {
                "eligible": content_length > 0,
                "content_length": content_length,
                "accept_ranges": accept_ranges == "bytes",
                "etag": etag,
                "last_modified": last_modified,
                "content_type": content_type,
            }
        finally:
            if owns_session:
                await active_session.close()

    @staticmethod
    async def _iter_8mb_chunks(response: aiohttp.ClientResponse):
        """Yield <= 8 MB plaintext chunks from an aiohttp response stream using an in-memory buffer."""
        buf = bytearray()
        chunk_size = fp.CHUNK_SIZE
        async for piece in response.content.iter_chunked(256 * 1024):
            if not piece:
                continue
            buf.extend(piece)
            while len(buf) >= chunk_size:
                yield bytes(buf[:chunk_size])
                del buf[:chunk_size]
        if buf:
            yield bytes(buf)

    async def _cleanup_orphan_chunks(self, client, uploaded_parts: List[List[Any]]) -> None:
        msg_ids = [int(p[1]) for p in uploaded_parts if isinstance(p, (list, tuple)) and len(p) >= 2 and p[1]]
        if msg_ids and client is not None and self.upload_strategy is not None:
            await self.upload_strategy.delete_orphan_messages(client, msg_ids)

    async def run_stream_ingest(
        self,
        task_id: str,
        url: str,
        target_folder_id: int,
        file_name: str,
        headers: Optional[Dict[str, str]] = None,
        cookies: Optional[List[Dict[str, Any]]] = None,
        proxy: str = "",
        resume_state: Optional[Dict[str, Any]] = None,
        progress_callback: Optional[Callable] = None,
        external_thumb_bytes: Optional[bytes] = None,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> Dict[str, Any]:
        """Stream HTTP media directly into encrypted 8 MB Telegram chunks with chunk-boundary Range resume."""
        client = await utils.ensure_client_connected(self.shared_state)
        if not client:
            return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

        normalized_url = IngestUrlRouter.normalize_url(url)
        owns_session = session is None
        active_session = session if session is not None else self._create_session(proxy=proxy)
        uploaded_parts: List[List[Any]] = []
        placeholder_path = f"stream://{task_id}"

        try:
            req_headers = dict(headers or {})
            cookie_hdr = _cookies_to_header(cookies)
            if cookie_hdr and "Cookie" not in req_headers:
                req_headers["Cookie"] = cookie_hdr

            pre = await self.preflight(url, headers=req_headers, proxy=proxy, session=active_session)
            if not pre["eligible"]:
                return {"success": False, "error_code": ErrorCode.INGEST_RANGE_UNSUPPORTED}

            total_size = int(pre["content_length"])
            existing_task = await asyncio.to_thread(self.queue_repo.get_task, task_id)
            existing_details: Dict[str, Any] = {}
            if existing_task is not None:
                loaded_details = await asyncio.to_thread(self.queue_repo.get_sub_task_file_details, task_id)
                existing_details = loaded_details or {}
            # A retry must reuse the persisted key material, otherwise chunks uploaded earlier
            # (encrypted under the old virtual_hash) would be mixed with chunks under a new key.
            if resume_state is None and existing_details.get("virtual_hash"):
                resume_state = {
                    key: existing_details[key]
                    for key in ("virtual_hash", "resume_etag", "resume_last_modified", "resume_content_length")
                    if existing_details.get(key)
                }
            virtual_hash = (resume_state or {}).get("virtual_hash") or secrets.token_hex(32)
            expected_etag = (resume_state or {}).get("resume_etag") or pre["etag"]
            expected_lm = (resume_state or {}).get("resume_last_modified") or pre["last_modified"]
            expected_len = int((resume_state or {}).get("resume_content_length") or total_size)

            if existing_task is None:
                now = time.time()
                await asyncio.to_thread(
                    self.queue_repo.create_main_task,
                    {
                        "task_id": task_id,
                        "type": "web_ingest",
                        "is_folder": False,
                        "status": "transferring",
                        "total_size": total_size,
                        "created_at": now,
                        "updated_at": now,
                        "local_path": placeholder_path,
                        "remote_id": int(target_folder_id),
                    },
                )
                await asyncio.to_thread(
                    self.queue_repo.create_sub_tasks_bulk,
                    [
                        {
                            "sub_task_id": task_id,
                            "main_task_id": task_id,
                            "status": "transferring",
                            "local_path": placeholder_path,
                            "remote_id": int(target_folder_id),
                            "total_size": total_size,
                            "file_hash": virtual_hash,
                            "file_details": None,
                        }
                    ],
                )

            details_payload = {
                "ingest_strategy": "memory_stream",
                "source_url": url,
                "normalized_url": normalized_url,
                "title": file_name,
                "is_virtual_hash": True,
                "virtual_hash": virtual_hash,
                "resume_etag": expected_etag,
                "resume_last_modified": expected_lm,
                "resume_content_length": expected_len,
            }
            # Preserve unrelated keys (for example ingest_options) so a paused or failed task stays recoverable.
            details_payload = {**existing_details, **details_payload}
            await asyncio.to_thread(self.queue_repo.update_sub_task_details, task_id, details_payload)
            await asyncio.to_thread(self.queue_repo.update_sub_task_stage, task_id, "fetching")

            prior_progress = await asyncio.to_thread(
                self.queue_repo.get_completed_parts_details, task_id
            )
            prior_part_nums = {int(p[0]) for p in prior_progress}
            k = self.compute_contiguous_completed_prefix(prior_part_nums)
            uploaded_parts = [list(p) for p in prior_progress if int(p[0]) <= k]

            # If there were non-contiguous trailing parts beyond k, clean them before resuming.
            stray_parts = [list(p) for p in prior_progress if int(p[0]) > k]
            if stray_parts:
                await self._cleanup_orphan_chunks(client, stray_parts)
                await asyncio.to_thread(self.queue_repo.clear_progress_parts, task_id)
                for p in uploaded_parts:
                    await asyncio.to_thread(self.queue_repo.add_progress_part, task_id, int(p[0]), int(p[1]), str(p[2]))

            # Invariant: reusing prior chunks requires the virtual_hash they were encrypted with.
            # Without persisted key material, mixing them with a fresh key would corrupt the file.
            if uploaded_parts and not (resume_state or {}).get("virtual_hash"):
                logger.warning(
                    "Stream ingest %s has uploaded chunks but no persisted virtual_hash; restarting from byte 0.",
                    task_id,
                )
                await self._cleanup_orphan_chunks(client, uploaded_parts)
                await asyncio.to_thread(self.queue_repo.clear_progress_parts, task_id)
                uploaded_parts = []
                k = 0

            ext = os.path.splitext(file_name)[1].lower()
            is_subblock_video = ext in VIDEO_SUBBLOCK_EXTENSIONS
            raw_existing_moov = existing_details.get("moov")
            stream_moov_layout = raw_existing_moov if isinstance(raw_existing_moov, str) and raw_existing_moov else None
            raw_existing_sb_parts = existing_details.get("sb_parts")
            if isinstance(raw_existing_sb_parts, list):
                subblock_parts_used: set[int] = {
                    int(p) for p in raw_existing_sb_parts if isinstance(p, int) and not isinstance(p, bool)
                }
            else:
                subblock_parts_used = set()
            stream_state: Dict[str, Any] = {
                "moov": stream_moov_layout,
                "sb_parts": subblock_parts_used,
                "is_last": False,
                "chunk_senders": {},
            }

            offset = k * fp.CHUNK_SIZE
            get_headers = dict(req_headers)
            if offset > 0:
                get_headers["Range"] = f"bytes={offset}-"
                if expected_etag:
                    get_headers["If-Range"] = expected_etag
                elif expected_lm:
                    get_headers["If-Range"] = expected_lm

            async with active_session.get(
                url, headers=get_headers, allow_redirects=True, **_apply_proxy_kwargs(proxy)
            ) as resp:
                if resp.status >= 400:
                    return {"success": False, "error_code": ErrorCode.INGEST_SOURCE_UNAVAILABLE}

                reset_needed = False
                if offset > 0:
                    if resp.status != 206:
                        reset_needed = True
                    else:
                        cr_parsed = _parse_content_range(resp.headers.get("Content-Range"))
                        resp_etag = str(resp.headers.get("ETag") or "")
                        if cr_parsed is None or cr_parsed[0] != offset:
                            reset_needed = True
                        elif cr_parsed[2] is not None and cr_parsed[2] != expected_len:
                            reset_needed = True
                        elif expected_etag and resp_etag and resp_etag != expected_etag:
                            reset_needed = True

                if reset_needed:
                    logger.info(
                        "Range/ETag mismatch on stream resume for %s (status=%s); resetting orphan chunks.",
                        task_id,
                        resp.status,
                    )
                    await self._cleanup_orphan_chunks(client, uploaded_parts)
                    await asyncio.to_thread(self.queue_repo.clear_progress_parts, task_id)
                    uploaded_parts = []
                    k = 0
                    offset = 0
                    virtual_hash = secrets.token_hex(32)
                    stream_state["moov"] = None
                    stream_state["sb_parts"] = set()
                    stream_state["is_last"] = False
                    details_payload.pop("moov", None)
                    details_payload.pop("sb_parts", None)

                    if resp.status == 206:
                        # Server returned partial slice with mismatched ETag/total; open fresh byte-0 stream
                        # and take the real total size from that full response, not from the discarded slice.
                        async with active_session.get(
                            url, headers=req_headers, allow_redirects=True, **_apply_proxy_kwargs(proxy)
                        ) as fresh_resp:
                            if fresh_resp.status >= 400:
                                return {"success": False, "error_code": ErrorCode.INGEST_SOURCE_UNAVAILABLE}
                            total_size = await self._persist_reset_details(
                                task_id, details_payload, virtual_hash, fresh_resp, pre
                            )
                            new_parts = await self._dispatch_response_stream(
                                task_id, fresh_resp, virtual_hash, total_size, start_part_num=1,
                                resume_context=[], progress_callback=progress_callback, uploaded_parts=uploaded_parts,
                                is_subblock_video=is_subblock_video, ext=ext,
                                details_payload=details_payload, stream_state=stream_state,
                            )
                    else:
                        total_size = await self._persist_reset_details(
                            task_id, details_payload, virtual_hash, resp, pre
                        )
                        new_parts = await self._dispatch_response_stream(
                            task_id, resp, virtual_hash, total_size, start_part_num=1,
                            resume_context=[], progress_callback=progress_callback, uploaded_parts=uploaded_parts,
                            is_subblock_video=is_subblock_video, ext=ext,
                            details_payload=details_payload, stream_state=stream_state,
                        )
                else:
                    new_parts = await self._dispatch_response_stream(
                        task_id,
                        resp,
                        virtual_hash,
                        total_size,
                        start_part_num=k + 1,
                        resume_context=uploaded_parts,
                        progress_callback=progress_callback,
                        uploaded_parts=uploaded_parts,
                        is_subblock_video=is_subblock_video,
                        ext=ext,
                        details_payload=details_payload,
                        stream_state=stream_state,
                    )

            await asyncio.to_thread(self.queue_repo.update_sub_task_stage, task_id, "uploading")
            preview_msg_id = None
            preview_hash = None
            has_thumb = False
            local_thumb_bytes = None
            is_video_stream = ext in VIDEO_THUMBNAIL_EXTENSIONS
            if external_thumb_bytes and self.upload_strategy is not None:
                thumb_bytes, _, _ = await self.upload_strategy._generate_upload_previews(
                    file_name,
                    external_thumb_bytes=external_thumb_bytes,
                    external_only=True,
                )
                if thumb_bytes:
                    local_thumb_bytes = thumb_bytes
                    if not is_video_stream:
                        # Only non-video streams store static cover images in preview_msg_id.
                        # Videos keep preview_msg_id=None so background backfill upgrades them to Animated WebP.
                        preview_hash = crypto_handler.hash_bytes(thumb_bytes)
                        try:
                            preview_msg_id, preview_hash = await self.upload_strategy._upload_preview_payload(
                                client, task_id, thumb_bytes, lambda *_args: None, "stream-ingest thumbnail"
                            )
                        except Exception as exc:
                            logger.warning("Stream ingest thumbnail upload failed for %s: %s", task_id, exc)
                            preview_msg_id = None
                        # Only flag a thumbnail when its message actually exists remotely.
                        has_thumb = preview_msg_id is not None
                        if not has_thumb:
                            preview_hash = None

            final_sb_parts = sorted(stream_state["sb_parts"])
            resolved_format_ver = (
                APP_VERSION if (not is_subblock_video or 1 in stream_state["sb_parts"]) else None
            )
            final_moov_layout = stream_state["moov"] or (
                "unknown" if ext in FASTSTART_EXTENSIONS else "non_mp4"
            )

            def _commit_main_db() -> tuple[int, int]:
                safe_name = file_name
                with self.main_db.locked_connection() as conn:
                    cur = conn.cursor()
                    counter = 1
                    while True:
                        cur.execute(
                            "SELECT 1 FROM file_folder_map WHERE folder_id = ? AND name = ? LIMIT 1",
                            (int(target_folder_id), safe_name),
                        )
                        if cur.fetchone() is None:
                            break
                        if "." in file_name and not file_name.startswith("."):
                            base, ext_part = file_name.rsplit(".", 1)
                            safe_name = f"{base} ({counter}).{ext_part}"
                        else:
                            safe_name = f"{file_name} ({counter})"
                        counter += 1
                return self.file_repo.add_file(
                    int(target_folder_id),
                    safe_name,
                    time.time(),
                    file_hash=virtual_hash,
                    size=float(total_size),
                    preview_msg_id=preview_msg_id,
                    preview_hash=preview_hash,
                    has_thumb=has_thumb,
                    format_ver=resolved_format_ver,
                )

            file_id, map_id = await asyncio.to_thread(_commit_main_db)
            if local_thumb_bytes and (has_thumb or is_video_stream):
                pack_publisher = getattr(self, "pack_publisher", None)
                thumb_mgr = getattr(getattr(self.upload_strategy, "context", None), "thumb_manager", None)
                try:
                    if pack_publisher is not None:
                        await pack_publisher.enqueue_buffered_thumbnail(file_id, local_thumb_bytes)
                    elif thumb_mgr is not None:
                        await asyncio.to_thread(thumb_mgr.save_thumbnails, {file_id: local_thumb_bytes})
                        if self.metadata_manager is not None and callable(
                            getattr(self.metadata_manager, "update_folder_thumbnails", None)
                        ):
                            await self.metadata_manager.update_folder_thumbnails(
                                client,
                                self.shared_state.group_id,
                                int(target_folder_id),
                                {file_id: local_thumb_bytes},
                                thumb_mgr,
                                updated_file_ids=[file_id],
                            )
                    if is_video_stream and not has_thumb:
                        def _mark_video_has_thumb() -> None:
                            with self.main_db.transaction() as conn:
                                conn.execute("UPDATE files SET has_thumb = 1 WHERE id = ?", (file_id,))

                        await asyncio.to_thread(_mark_video_has_thumb)
                        has_thumb = True
                except Exception as thumb_exc:
                    logger.warning("Stream ingest local/pack thumbnail sync failed for %s: %s", task_id, thumb_exc)
            transfer_metadata: Dict[str, Any] = {"source_url": normalized_url}
            if is_subblock_video:
                transfer_metadata["sb_parts"] = final_sb_parts
                transfer_metadata["moov"] = final_moov_layout
            await self.metadata_manager.process_file_transfer(
                client,
                self.shared_state.api_id,
                int(target_folder_id),
                file_id,
                new_parts,
                metadata=transfer_metadata,
                chunk_senders=stream_state.get("chunk_senders") or None,
            )
            await asyncio.to_thread(
                self.queue_repo.add_ingest_history,
                normalized_url,
                virtual_hash,
                file_name,
                int(target_folder_id),
            )
            await asyncio.to_thread(self.queue_repo.update_sub_task_stage, task_id, "completed")
            await asyncio.to_thread(self.queue_repo.update_main_task_status, task_id, "completed", time.time())
            return {
                "success": True,
                "task_id": task_id,
                "file_id": file_id,
                "map_id": map_id,
                "file_hash": virtual_hash,
                "file_size": total_size,
                "parts": new_parts,
            }
        finally:
            # Cancellation intentionally keeps uploaded chunks and task_progress so a paused task can resume
            # from its Range checkpoint; callers that really cancel must invoke discard_task_chunks().
            if owns_session:
                await active_session.close()

    async def discard_task_chunks(self, task_id: str) -> None:
        """Delete already-uploaded chunks and persisted progress for a cancelled Strategy 2 task."""
        client = await utils.ensure_client_connected(self.shared_state)
        parts = await asyncio.to_thread(self.queue_repo.get_completed_parts_details, task_id)
        await self._cleanup_orphan_chunks(client, [list(p) for p in parts])
        await asyncio.to_thread(self.queue_repo.clear_progress_parts, task_id)

    async def _persist_reset_details(
        self,
        task_id: str,
        details_payload: Dict[str, Any],
        virtual_hash: str,
        response: aiohttp.ClientResponse,
        pre: Dict[str, Any],
    ) -> int:
        """Re-seed resume metadata from a full byte-0 response and return its total size."""
        total_size = int(response.headers.get("Content-Length") or pre["content_length"])
        details_payload["virtual_hash"] = virtual_hash
        details_payload["resume_etag"] = str(response.headers.get("ETag") or pre["etag"])
        details_payload["resume_last_modified"] = str(
            response.headers.get("Last-Modified") or pre["last_modified"]
        )
        details_payload["resume_content_length"] = total_size
        await asyncio.to_thread(self.queue_repo.update_sub_task_details, task_id, details_payload)
        return total_size

    async def _dispatch_response_stream(
        self,
        task_id: str,
        response: aiohttp.ClientResponse,
        virtual_hash: str,
        total_size: int,
        start_part_num: int,
        resume_context: List[List[Any]],
        progress_callback: Optional[Callable],
        uploaded_parts: List[List[Any]],
        *,
        is_subblock_video: bool = False,
        ext: str = "",
        details_payload: Optional[Dict[str, Any]] = None,
        stream_state: Optional[Dict[str, Any]] = None,
    ) -> List[List[Any]]:
        loop = asyncio.get_running_loop()
        pending_db_writes: List[asyncio.Future] = []
        state = stream_state if stream_state is not None else {"moov": None, "sb_parts": set(), "is_last": False}

        def _chunk_cb(part_num: int, global_msg_id: int, part_hash: str) -> None:
            uploaded_parts.append([part_num, global_msg_id, part_hash])
            fut = loop.run_in_executor(
                None,
                self.queue_repo.add_progress_part,
                task_id,
                part_num,
                global_msg_id,
                part_hash,
            )
            pending_db_writes.append(fut)

        def _disp_progress(current: int, total: int) -> None:
            if progress_callback:
                progress_callback(task_id, current, total, "encrypting")

        def _schedule_details_persist(snapshot: Dict[str, Any]) -> None:
            def _submit() -> None:
                fut = loop.run_in_executor(
                    None,
                    self.queue_repo.update_sub_task_details,
                    task_id,
                    snapshot,
                )
                pending_db_writes.append(fut)

            loop.call_soon_threadsafe(_submit)

        async def _iter_with_eof_flag():
            raw_iter = self._iter_8mb_chunks(response)
            has_pending = False
            pending = b""
            try:
                async for chunk in raw_iter:
                    if not has_pending:
                        pending = chunk
                        has_pending = True
                        continue
                    state["is_last"] = False
                    yield pending
                    pending = chunk
                if has_pending:
                    state["is_last"] = True
                    yield pending
            finally:
                if hasattr(raw_iter, "aclose"):
                    try:
                        await raw_iter.aclose()
                    except Exception:
                        pass

        def _video_chunk_encryptor(part_num: int, plain_bytes: bytes, key: bytes) -> bytes:
            if part_num == 1:
                moov_layout = (
                    inspect_mp4_moov_layout(plain_bytes)
                    if ext in FASTSTART_EXTENSIONS
                    else "non_mp4"
                )
                state["moov"] = moov_layout
                state["sb_parts"].add(1)
                if details_payload is not None:
                    details_payload["moov"] = moov_layout
                    details_payload["sb_parts"] = sorted(state["sb_parts"])
                    _schedule_details_persist(dict(details_payload))
                return crypto_handler.encrypt_subblocked(plain_bytes, key)
            if state["is_last"]:
                moov_layout = state["moov"] or "unknown"
                if ext in FASTSTART_EXTENSIONS and moov_layout in ("moov_after_mdat", "unknown"):
                    state["sb_parts"].add(part_num)
                    if details_payload is not None:
                        details_payload["sb_parts"] = sorted(state["sb_parts"])
                        _schedule_details_persist(dict(details_payload))
                    return crypto_handler.encrypt_subblocked(plain_bytes, key)
            return crypto_handler.encrypt(plain_bytes, key)

        chunk_iter = _iter_with_eof_flag() if is_subblock_video else self._iter_8mb_chunks(response)
        chunk_encryptor = _video_chunk_encryptor if is_subblock_video else None

        try:
            return await TransferDispatcher.dispatch_upload_stream(
                self.shared_state,
                self.shared_state.group_id,
                chunk_iter,
                virtual_hash,
                total_size,
                start_part_num=start_part_num,
                progress_callback=_disp_progress if progress_callback else None,
                resume_context=resume_context,
                chunk_callback=_chunk_cb,
                chunk_encryptor=chunk_encryptor,
                chunk_senders_out=state.setdefault("chunk_senders", {}),
            )
        finally:
            # Flush any call_soon_threadsafe(_submit) callbacks queued by executor threads before gathering.
            await asyncio.sleep(0)
            if pending_db_writes:
                results = await asyncio.gather(*pending_db_writes, return_exceptions=True)
                for res in results:
                    if isinstance(res, Exception):
                        logger.warning("Stream progress DB write failed for %s: %s", task_id, res)

    async def download_to_local(
        self,
        task_id: str,
        url: str,
        dest_path: Path,
        headers: Optional[Dict[str, str]] = None,
        cookies: Optional[List[Dict[str, Any]]] = None,
        proxy: str = "",
        progress_callback: Optional[Callable] = None,
        session: Optional[aiohttp.ClientSession] = None,
    ) -> Dict[str, Any]:
        """Download direct HTTP media to a local file cleanly via a staging .part file."""
        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        part_path = target.with_name(f"{target.name}.part")

        req_headers = dict(headers or {})
        cookie_hdr = _cookies_to_header(cookies)
        if cookie_hdr and "Cookie" not in req_headers:
            req_headers["Cookie"] = cookie_hdr

        owns_session = session is None
        active_session = session if session is not None else self._create_session(proxy=proxy)
        downloaded = 0
        try:
            async with active_session.get(
                url, headers=req_headers, allow_redirects=True, **_apply_proxy_kwargs(proxy)
            ) as resp:
                if resp.status >= 400:
                    return {"success": False, "error_code": ErrorCode.INGEST_SOURCE_UNAVAILABLE}
                total_size = int(resp.headers.get("Content-Length") or 0)
                with open(part_path, "wb") as fh:
                    async for piece in resp.content.iter_chunked(256 * 1024):
                        if not piece:
                            continue
                        fh.write(piece)
                        downloaded += len(piece)
                        if progress_callback:
                            pct = int(min(99, (downloaded * 100) / total_size)) if total_size > 0 else 50
                            progress_callback({
                                "stage": "fetching",
                                "progress": pct,
                                "uploaded_bytes": downloaded,
                                "total_bytes": total_size or downloaded,
                            })
            part_path.replace(target)
            return {
                "success": True,
                "task_id": task_id,
                "local_path": str(target),
                "file_size": downloaded,
            }
        except asyncio.CancelledError:
            part_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            part_path.unlink(missing_ok=True)
            logger.warning("Direct local stream download failed for %s: %s", task_id, exc)
            return {"success": False, "error_code": ErrorCode.TASK_FAILED}
        finally:
            if owns_session:
                await active_session.close()
