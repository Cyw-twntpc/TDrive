"""Forward-import planner, batch executor, tree materializer, and rollback helpers for ShareService."""

import asyncio
import base64
import inspect
import logging
import os
import sqlite3
import time
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from core_app.application.share.share_packager import build_import_folder_name
from core_app.core.app_info import APP_VERSION
from core_app.infrastructure.database.main_db.database import FOLDER_TYPE_SHARED_IMPORT
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.local_fs.file_processor import VIDEO_SUBBLOCK_EXTENSIONS
from core_app.migrations.video_subblock_compat import SUBBLOCK_BACKFILL_VERSION

logger = logging.getLogger(__name__)


def _resolve_imported_format_ver(meta: Any, file_name_or_ext: str) -> str | None:
    """Resolve files.format_ver for an imported chunked file from its package metadata."""
    ext = os.path.splitext(str(file_name_or_ext or ""))[1].lower()
    if ext and ext not in VIDEO_SUBBLOCK_EXTENSIONS:
        return APP_VERSION
    if isinstance(meta, dict):
        sb_parts = meta.get("sb_parts")
        if isinstance(sb_parts, list) and any(
            isinstance(p, int) and not isinstance(p, bool) for p in sb_parts
        ):
            return APP_VERSION
        sb_v = meta.get("sb_v")
        if isinstance(sb_v, int) and not isinstance(sb_v, bool) and sb_v >= SUBBLOCK_BACKFILL_VERSION:
            return APP_VERSION
    # Fail-safe when real share packages omit "name" from files_map entries:
    # leave format_ver=None so post-login alignment classifies via file_folder_map.name.
    return None


def _facade():
    from core_app.application.share import share_service

    return share_service


class ShareForwardImportMixin:
    """Mixin handling share import forwarding, DB materialization, and atomic rollback."""

    if TYPE_CHECKING:
        shared_state: Any
        main_db: Any
        def _emit_progress(self, *args: Any, **kwargs: Any) -> None: ...
        def _sanitize_import_name(self, name: Any, fallback: str = ...) -> str: ...
        def _sanitize_avatar_b64(self, value: Any) -> Optional[str]: ...
        @staticmethod
        def _validate_package_chunks(file_hash: str, chunks: Any) -> List[List[Any]]: ...
        async def _resolve_relay_peer(self, client: Any, invite_hash: str) -> Any: ...

    async def _forward_relay_file_to_storage(
        self,
        client,
        relay_peer: Any,
        file_hash: str,
        fdata: Dict[str, Any],
        file_repo,
    ) -> Tuple[int, Optional[bytes]]:
        """Forward file chunks & preview from relay channel into receiver's storage group and register file."""
        mod = _facade()
        chunks = fdata.get("chunks") or []
        if not chunks:
            raise ValueError(f"Package entry for {file_hash} contains no chunks.")

        target_g_idx, target_tg_gid = mod.utils.get_upload_target(self.shared_state, self.shared_state.group_id)
        raw_chunk_ids = [int(c[1]) for c in chunks]
        forwarded_chunk_ids = await mod.telegram_comms.forward_messages_batched(
            client, relay_peer, target_tg_gid, raw_chunk_ids
        )
        new_chunks = [
            [c[0], mod.utils.encode_global_msg_id(target_g_idx, new_raw_id), c[2] if len(c) > 2 else ""]
            for c, new_raw_id in zip(chunks, forwarded_chunk_ids)
        ]
        self.shared_state.current_group_msg_count += len(new_chunks)
        await mod.telegram_comms.check_and_rotate_group_if_needed(self.shared_state)

        new_preview_global_id: Optional[int] = None
        preview_hash: Optional[str] = None
        preview_info = fdata.get("preview")
        if isinstance(preview_info, dict) and preview_info.get("msg_id"):
            p_g_idx, p_tg_gid = mod.utils.get_upload_target(self.shared_state, self.shared_state.group_id)
            fwd_preview = await mod.telegram_comms.forward_messages_batched(
                client, relay_peer, p_tg_gid, [int(preview_info["msg_id"])]
            )
            new_preview_global_id = mod.utils.encode_global_msg_id(p_g_idx, fwd_preview[0])
            preview_hash = preview_info.get("hash")
            self.shared_state.current_group_msg_count += 1
            await mod.telegram_comms.check_and_rotate_group_if_needed(self.shared_state)

        thumb_bytes: Optional[bytes] = None
        if fdata.get("thumb_b64"):
            try:
                thumb_bytes = base64.b64decode(fdata["thumb_b64"])
            except Exception as exc:
                logger.warning(f"Failed to decode thumbnail bytes for {file_hash}: {exc}")

        raw_meta_val = fdata.get("meta")
        raw_meta: Dict[str, Any] = raw_meta_val if isinstance(raw_meta_val, dict) else {}
        resolved_format_ver = _resolve_imported_format_ver(raw_meta, str(fdata.get("name") or ""))

        def _insert_or_lookup_content():
            try:
                return file_repo.insert_file_content(
                    file_hash,
                    float(fdata.get("size") or 0),
                    new_preview_global_id,
                    preview_hash,
                    None,
                    bool(thumb_bytes),
                    format_ver=resolved_format_ver,
                )
            except sqlite3.IntegrityError:
                existing_fid = file_repo.find_file_by_hash(file_hash)
                if existing_fid is None:
                    raise
                return existing_fid

        new_file_id = await asyncio.to_thread(_insert_or_lookup_content)

        sanitized_meta = {k: v for k, v in raw_meta.items() if k != "sb_v"}
        from core_app.infrastructure.telegram.client_hub.routing import resolve_client_sender_id

        main_uid, _ = resolve_client_sender_id(client)
        chunk_senders = (
            {
                int(c[1]): main_uid
                for c in new_chunks
                if isinstance(c, (list, tuple)) and len(c) >= 2 and c[1]
            }
            if main_uid is not None
            else None
        )
        await self.shared_state.metadata_manager.process_file_transfer(
            client,
            self.shared_state.api_id,
            0,
            new_file_id,
            new_chunks,
            metadata=sanitized_meta,
            chunk_senders=chunk_senders,
        )
        return new_file_id, thumb_bytes

    def _materialize_imported_tree(
        self,
        root_items: List[Dict[str, Any]],
        sharer_name: str,
        sharer_avatar_b64: Optional[str],
        hash_to_file_id: Dict[str, int],
        new_thumbs_by_file_id: Dict[int, bytes],
    ) -> Tuple[int, int, str, Dict[int, Dict[int, bytes]], int, int]:
        """Persist imported folder & file hierarchy under the special shared_root folder."""
        mod = _facade()
        folder_repo = FolderRepository(self.main_db)
        file_repo = mod.FileRepository(self.main_db)

        shared_root_id = folder_repo.get_shared_root_id()
        desired_root_name = self._sanitize_import_name(build_import_folder_name(sharer_name), fallback="Shared Import")
        folder_thumbs_map: Dict[int, Dict[int, bytes]] = defaultdict(dict)
        counts = {"folders": 0, "files": 0}

        with self.main_db.batch_write():
            unique_root_name = folder_repo.ensure_unique_folder_name(shared_root_id, desired_root_name)
            import_folder_id = folder_repo.add_folder(
                shared_root_id,
                unique_root_name,
                folder_type=FOLDER_TYPE_SHARED_IMPORT,
                icon_data=self._sanitize_avatar_b64(sharer_avatar_b64),
            )

            def _insert_nodes(parent_id: int, nodes: List[Dict[str, Any]]) -> None:
                for node in nodes:
                    ntype = node.get("type")
                    raw_name = self._sanitize_import_name(node.get("name"), fallback="Untitled")
                    if ntype == "folder":
                        unique_name = folder_repo.ensure_unique_folder_name(parent_id, raw_name)
                        sub_id = folder_repo.add_folder(parent_id, unique_name)
                        counts["folders"] += 1
                        _insert_nodes(sub_id, node.get("children") or [])
                    elif ntype == "file":
                        fhash = node.get("hash")
                        if fhash not in hash_to_file_id:
                            continue
                        fid = hash_to_file_id[fhash]
                        unique_file = self._ensure_unique_file_name(parent_id, raw_name)
                        file_repo.add_file(
                            parent_id,
                            unique_file,
                            float(node.get("modif_date") or time.time()),
                            file_id=fid,
                        )
                        counts["files"] += 1
                        if fid in new_thumbs_by_file_id:
                            folder_thumbs_map[parent_id][fid] = new_thumbs_by_file_id[fid]

            _insert_nodes(import_folder_id, root_items)

        return (
            shared_root_id,
            import_folder_id,
            unique_root_name,
            dict(folder_thumbs_map),
            counts["folders"],
            counts["files"],
        )

    def _ensure_unique_file_name(self, folder_id: int, desired_name: str) -> str:
        """Return a collision-free file name inside folder_id."""
        with self.main_db.locked_connection() as conn:
            cursor = conn.cursor()
            candidate = desired_name
            counter = 1
            while True:
                cursor.execute(
                    "SELECT 1 FROM file_folder_map WHERE folder_id = ? AND name = ? LIMIT 1",
                    (folder_id, candidate),
                )
                if cursor.fetchone() is None:
                    return candidate
                if "." in desired_name and not desired_name.startswith("."):
                    base, ext = desired_name.rsplit(".", 1)
                    candidate = f"{base} ({counter}).{ext}"
                else:
                    candidate = f"{desired_name} ({counter})"
                counter += 1

    async def _rollback_failed_import(
        self,
        client,
        rollback_msgs_by_group: Dict[int, List[int]],
        inserted_file_ids: List[int],
        rollback_fwd_keys: Optional[List[str]] = None,
    ) -> None:
        """Best-effort rollback of unreferenced imported file rows, forward_db records, and forwarded/map messages."""
        mod = _facade()
        if inserted_file_ids:
            def _purge_files():
                unique_fids = list(dict.fromkeys(inserted_file_ids))
                file_repo = mod.FileRepository(self.main_db)
                with self.main_db.batch_write():
                    conn = self.main_db._get_conn()
                    cursor = conn.cursor()
                    for i in range(0, len(unique_fids), 900):
                        batch = unique_fids[i:i + 900]
                        ph = ",".join("?" for _ in batch)
                        file_repo._execute_write(
                            cursor,
                            f"DELETE FROM files WHERE id IN ({ph}) "
                            f"AND NOT EXISTS (SELECT 1 FROM file_folder_map m WHERE m.file_id = files.id)",
                            tuple(batch),
                            score=1,
                        )
            try:
                await asyncio.to_thread(_purge_files)
            except Exception as exc:
                logger.warning("Failed to roll back orphan imported file rows: %s", exc)

        if rollback_fwd_keys:
            def _purge_forward_rows():
                from core_app.infrastructure.database.forward_db import ForwardDatabaseConnection, ForwardRepository

                file_repo = mod.FileRepository(self.main_db)
                # Snapshot unreferenced keys before entering fwd_db.batch_write() to avoid cross-DB lock nesting.
                orphan_keys = [
                    fwd_key
                    for fwd_key in dict.fromkeys(str(k) for k in rollback_fwd_keys if k)
                    if file_repo.count_files_by_forward_key(fwd_key) == 0
                ]
                if not orphan_keys:
                    return
                fwd_db = ForwardDatabaseConnection()
                fwd_repo = ForwardRepository(fwd_db)
                with fwd_db.batch_write():
                    for fwd_key in orphan_keys:
                        fwd_repo.delete_media_by_key(fwd_key)
            try:
                await asyncio.to_thread(_purge_forward_rows)
            except Exception as exc:
                logger.warning("Failed to roll back forward_db records: %s", exc)

        if client and rollback_msgs_by_group:
            for tg_gid, mids in rollback_msgs_by_group.items():
                unique_mids = list(dict.fromkeys(m for m in mids if isinstance(m, int) and m > 0))
                if not tg_gid or not unique_mids:
                    continue
                del_task = asyncio.create_task(
                    mod.telegram_comms.delete_messages_batched(client, tg_gid, unique_mids)
                )
                try:
                    await asyncio.wait_for(asyncio.shield(del_task), timeout=8.0)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Failed to delete rolled-back import messages in %s: %s", tg_gid, exc)

    def _plan_chunked_import_ops(
        self, chunked_missing_hashes: List[str], files_map: Dict[str, Any]
    ) -> Tuple[List[Tuple[str, str, int, int, Any]], Dict[str, List[Optional[List[Any]]]], Dict[str, Optional[int]], Dict[str, int]]:
        """Validate chunk descriptors and build the flat forwarding operation list."""
        flat_ops: List[Tuple[str, str, int, int, Any]] = []
        new_chunks_by_hash: Dict[str, List[Optional[List[Any]]]] = {}
        new_preview_by_hash: Dict[str, Optional[int]] = {}
        remaining_ops: Dict[str, int] = {}

        for fhash in chunked_missing_hashes:
            fdata = files_map[fhash]
            validated_chunks = self._validate_package_chunks(fhash, fdata.get("chunks"))
            new_chunks_by_hash[fhash] = [None] * len(validated_chunks)
            new_preview_by_hash[fhash] = None
            op_count = len(validated_chunks)

            for pos, chunk in enumerate(validated_chunks):
                part_hash = chunk[2] if len(chunk) > 2 else ""
                flat_ops.append((fhash, "chunk", pos, int(chunk[1]), (chunk[0], part_hash)))

            preview_info = fdata.get("preview")
            if isinstance(preview_info, dict) and preview_info.get("msg_id"):
                flat_ops.append((fhash, "preview", 0, int(preview_info["msg_id"]), None))
                op_count += 1
            remaining_ops[fhash] = op_count

        return flat_ops, new_chunks_by_hash, new_preview_by_hash, remaining_ops

    async def _execute_chunked_forward_batches(
        self,
        client,
        relay_peer: Any,
        flat_ops: List[Tuple[str, str, int, int, Any]],
        new_chunks_by_hash: Dict[str, List[Optional[List[Any]]]],
        new_preview_by_hash: Dict[str, Optional[int]],
        remaining_ops: Dict[str, int],
        completed_files: int,
        total_unique: int,
        dedup_count: int,
        progress_cb,
        rollback_msgs_by_group: Optional[Dict[int, List[int]]],
    ) -> int:
        """Forward planned chunk and preview messages in capacity-bounded super-batches."""
        mod = _facade()
        cursor_idx = 0
        while cursor_idx < len(flat_ops):
            max_msgs = int(getattr(self.shared_state, "max_group_messages", 995000) or 995000)
            cur_msgs = int(getattr(self.shared_state, "current_group_msg_count", 0) or 0)
            capacity = max(1, max_msgs - cur_msgs)
            step = min(100, capacity)
            batch_ops = flat_ops[cursor_idx:cursor_idx + step]
            cursor_idx += len(batch_ops)

            target_g_idx, target_tg_gid = mod.utils.get_upload_target(self.shared_state, self.shared_state.group_id)
            raw_ids = [op[3] for op in batch_ops]
            forwarded_ids = await mod.telegram_comms.forward_messages_batched(
                client, relay_peer, target_tg_gid, raw_ids, batch_size=len(raw_ids)
            )
            if rollback_msgs_by_group is not None and target_tg_gid:
                rollback_msgs_by_group[target_tg_gid].extend(forwarded_ids)

            for (fhash, kind, pos, _raw_id, extra), new_raw_id in zip(batch_ops, forwarded_ids):
                encoded_gid = mod.utils.encode_global_msg_id(target_g_idx, new_raw_id)
                if kind == "chunk":
                    part_num, part_hash = extra
                    new_chunks_by_hash[fhash][pos] = [part_num, encoded_gid, part_hash]
                else:
                    new_preview_by_hash[fhash] = encoded_gid
                remaining_ops[fhash] -= 1
                if remaining_ops[fhash] == 0:
                    completed_files += 1

            self.shared_state.current_group_msg_count += len(forwarded_ids)
            await mod.telegram_comms.check_and_rotate_group_if_needed(self.shared_state)
            self._emit_progress(progress_cb, "forwarding", completed_files, total_unique, dedup_count)
        return completed_files

    def _insert_chunked_file_rows(
        self,
        file_repo,
        chunked_missing_hashes: List[str],
        files_map: Dict[str, Any],
        new_preview_by_hash: Dict[str, Optional[int]],
        decoded_thumbs: Dict[str, Optional[bytes]],
    ) -> Tuple[List[Tuple[str, int]], Dict[str, int]]:
        """Batch-insert newly forwarded chunked file rows using per-row SAVEPOINTs."""
        newly_created: List[Tuple[str, int]] = []
        resolved_existing: Dict[str, int] = {}
        if not chunked_missing_hashes:
            return newly_created, resolved_existing
        with self.main_db.batch_write():
            conn = file_repo._get_conn()
            cursor = conn.cursor()
            for fhash in chunked_missing_hashes:
                fdata = files_map[fhash]
                preview_info = fdata.get("preview")
                p_hash = preview_info.get("hash") if isinstance(preview_info, dict) else None
                has_thumb = bool(decoded_thumbs.get(fhash))
                raw_meta = fdata.get("meta") if isinstance(fdata.get("meta"), dict) else {}
                resolved_format_ver = _resolve_imported_format_ver(raw_meta, str(fdata.get("name") or ""))
                cursor.execute("SAVEPOINT sp_import_file")
                try:
                    file_repo._execute_write(
                        cursor,
                        "INSERT INTO files (hash, size, preview_msg_id, preview_hash, map_msg_id, has_thumb, format_ver) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            fhash,
                            float(fdata.get("size") or 0),
                            new_preview_by_hash[fhash],
                            p_hash,
                            None,
                            1 if has_thumb else 0,
                            resolved_format_ver,
                        ),
                        score=1,
                    )
                    new_fid = cursor.lastrowid
                    cursor.execute("RELEASE SAVEPOINT sp_import_file")
                    newly_created.append((fhash, new_fid))
                except sqlite3.IntegrityError:
                    cursor.execute("ROLLBACK TO SAVEPOINT sp_import_file")
                    cursor.execute("RELEASE SAVEPOINT sp_import_file")
                    existing_fid = file_repo.find_file_by_hash(fhash)
                    if existing_fid is None:
                        raise
                    resolved_existing[fhash] = existing_fid
        return newly_created, resolved_existing

    async def _upload_import_maps(
        self,
        client,
        file_repo,
        newly_created_files: List[Tuple[str, int]],
        new_chunks_by_hash: Dict[str, List[Optional[List[Any]]]],
        files_map: Dict[str, Any],
        rollback_msgs_by_group: Optional[Dict[int, List[int]]],
    ) -> None:
        """Upload independent chunk map files concurrently and persist their message IDs."""
        if not newly_created_files:
            return
        mod = _facade()
        mm = self.shared_state.metadata_manager
        api_id = self.shared_state.api_id
        sem = asyncio.Semaphore(4)
        target_lock = asyncio.Lock()
        map_updates: List[Tuple[int, int, Optional[int]]] = []
        from core_app.infrastructure.telegram.client_hub.routing import resolve_client_sender_id

        main_uid, _ = resolve_client_sender_id(client)

        async def _upload_one_map(fhash: str, fid: int) -> None:
            raw_meta = files_map[fhash].get("meta")
            sanitized_meta = (
                {k: v for k, v in raw_meta.items() if k != "sb_v"}
                if isinstance(raw_meta, dict)
                else {}
            )
            chunks_list = new_chunks_by_hash[fhash]
            file_entry: Dict[str, Any] = {"c": chunks_list, "m": sanitized_meta}
            if main_uid is not None:
                file_entry["s"] = {
                    str(int(c[1])): main_uid
                    for c in chunks_list
                    if isinstance(c, (list, tuple)) and len(c) >= 2 and c[1]
                }
            map_data = {str(fid): file_entry}
            async with sem:
                async with target_lock:
                    await mod.telegram_comms.check_and_rotate_group_if_needed(self.shared_state)
                    _, map_tg_gid = mod.utils.get_upload_target(self.shared_state, self.shared_state.group_id)
                    self.shared_state.current_group_msg_count += 1
                save_with_sender = getattr(mm, "save_map_file_with_sender", None)
                if inspect.iscoroutinefunction(save_with_sender):
                    map_global_id, map_sender_id = await save_with_sender(
                        client, map_tg_gid, api_id, map_data
                    )
                else:
                    map_global_id = await mm.save_map_file(client, map_tg_gid, api_id, map_data)
                    map_sender_id = None
                if rollback_msgs_by_group is not None and map_tg_gid:
                    try:
                        _, raw_mid = mod.utils.decode_global_msg_id(map_global_id)
                        rollback_msgs_by_group[map_tg_gid].append(raw_mid)
                    except (TypeError, ValueError):
                        pass
                map_updates.append((fid, map_global_id, map_sender_id))

        async with asyncio.TaskGroup() as tg:
            for fhash, fid in newly_created_files:
                tg.create_task(_upload_one_map(fhash, fid))
        await asyncio.to_thread(file_repo.update_file_map_msg_ids_batch, map_updates)

    async def _import_native_forwarded_files(
        self,
        client,
        relay_peer: Any,
        native_missing_hashes: List[str],
        files_map: Dict[str, Any],
        file_repo,
        hash_to_file_id: Dict[str, int],
        inserted_file_ids: Optional[List[int]],
        rollback_msgs_by_group: Optional[Dict[int, List[int]]],
        rollback_fwd_keys: Optional[List[str]],
        completed_files: int,
        total_unique: int,
        dedup_count: int,
        progress_cb,
    ) -> int:
        """Zero-traffic forward Share v2 native media into the recipient's private forward vault."""
        from core_app.application.ingest.forward_ingest_service import ForwardIngestService
        from core_app.infrastructure.database.forward_db import ForwardRepository

        mod = _facade()
        fwd_ingest = ForwardIngestService(self.shared_state, self.main_db)
        fwd_repo = ForwardRepository()

        for fhash in native_missing_hashes:
            fdata = files_map[fhash]
            relay_msg_id = int(fdata["relay_msg_id"])
            mmeta = fdata.get("media_meta") or {}
            tg_uid = mmeta.get("tg_file_unique_id")

            existing_fwd = await asyncio.to_thread(fwd_repo.find_by_unique_id, tg_uid) if tg_uid else None
            if existing_fwd is not None:
                fwd_key = str(existing_fwd["forward_key"])
            else:
                active_chan = await fwd_ingest.ensure_active_forward_channel(client)
                target_fwd_tg_id = int(active_chan["telegram_channel_id"])
                fwd_ids = await mod.telegram_comms.forward_messages_batched(
                    client, relay_peer, target_fwd_tg_id, [relay_msg_id], batch_size=1
                )
                if rollback_msgs_by_group is not None:
                    rollback_msgs_by_group[target_fwd_tg_id].extend(fwd_ids)
                fwd_key = await asyncio.to_thread(
                    fwd_repo.add_forwarded_media,
                    int(active_chan["channel_index"]),
                    int(fwd_ids[0]),
                    int(mmeta.get("src_chat_id") or 0),
                    int(mmeta.get("src_msg_id") or 0),
                    str(mmeta.get("media_type") or "document"),
                    int(fdata.get("size") or 0),
                    tg_file_unique_id=tg_uid,
                    mime_type=mmeta.get("mime_type"),
                    duration_sec=float(mmeta.get("duration_sec") or 0.0),
                    width=int(mmeta.get("width") or 0),
                    height=int(mmeta.get("height") or 0),
                )
                if rollback_fwd_keys is not None:
                    rollback_fwd_keys.append(fwd_key)

            def _insert_native_file(fh: str = fhash, fk: str = fwd_key, fsz: float = float(fdata.get("size") or 0)) -> int:
                with self.main_db.batch_write():
                    conn = file_repo._get_conn()
                    cursor = conn.cursor()
                    cursor.execute("SAVEPOINT sp_import_native")
                    try:
                        file_repo._execute_write(
                            cursor,
                            "INSERT INTO files (hash, size, preview_msg_id, preview_hash, map_msg_id, has_thumb, forward_key, format_ver) "
                            "VALUES (?, ?, NULL, NULL, NULL, 0, ?, ?)",
                            (fh, fsz, fk, APP_VERSION),
                            score=1,
                        )
                        new_fid = int(cursor.lastrowid)
                        cursor.execute("RELEASE SAVEPOINT sp_import_native")
                        return new_fid
                    except sqlite3.IntegrityError:
                        cursor.execute("ROLLBACK TO SAVEPOINT sp_import_native")
                        cursor.execute("RELEASE SAVEPOINT sp_import_native")
                        existing_fid = file_repo.find_file_by_hash(fh)
                        if existing_fid is None:
                            raise
                        return int(existing_fid)

            fid = await asyncio.to_thread(_insert_native_file)
            hash_to_file_id[fhash] = fid
            if inserted_file_ids is not None:
                inserted_file_ids.append(fid)
            completed_files += 1
            self._emit_progress(progress_cb, "forwarding", completed_files, total_unique, dedup_count)

        return completed_files

    async def _forward_import_files(
        self,
        client,
        relay_peer: Any,
        files_map: Dict[str, Any],
        file_repo,
        progress_cb,
        invite_hash: Optional[str] = None,
        joined_by_us: bool = False,
        rollback_msgs_by_group: Optional[Dict[int, List[int]]] = None,
        inserted_file_ids: Optional[List[int]] = None,
        rollback_fwd_keys: Optional[List[str]] = None,
    ) -> Tuple[Dict[str, int], Dict[int, bytes], int, Any, bool]:
        """Deduplicate, super-batch forward missing files, and concurrently upload map files."""
        total_unique = len(files_map)
        self._emit_progress(progress_cb, "forwarding", 0, total_unique, 0)
        if not files_map:
            return {}, {}, 0, relay_peer, joined_by_us

        existing_map = await asyncio.to_thread(file_repo.find_files_by_hashes, list(files_map.keys()))
        hash_to_file_id: Dict[str, int] = dict(existing_map)
        dedup_count = len(existing_map)
        new_thumbs_by_file_id: Dict[int, bytes] = {}
        missing_hashes = [fhash for fhash in files_map.keys() if fhash not in existing_map]

        if dedup_count > 0:
            self._emit_progress(progress_cb, "forwarding", dedup_count, total_unique, dedup_count)
            # Backfill thumbnails for already-existing files lacking has_thumb when share package carries one.
            dedup_thumb_candidates: Dict[int, bytes] = {}
            for fhash, existing_fid in existing_map.items():
                fdata = files_map.get(fhash) or {}
                if fdata.get("thumb_b64"):
                    try:
                        dedup_thumb_candidates[int(existing_fid)] = base64.b64decode(fdata["thumb_b64"])
                    except Exception as exc:
                        logger.warning(f"Failed to decode dedup thumbnail bytes for {fhash}: {exc}")
            if dedup_thumb_candidates:
                def _apply_missing_dedup_thumbs() -> Dict[int, bytes]:
                    applied: Dict[int, bytes] = {}
                    cand_ids = list(dedup_thumb_candidates.keys())
                    with self.main_db.batch_write():
                        with self.main_db.transaction() as conn:
                            cur = conn.cursor()
                            for i in range(0, len(cand_ids), 900):
                                batch = cand_ids[i:i + 900]
                                ph = ",".join("?" for _ in batch)
                                cur.execute(
                                    f"SELECT id FROM files WHERE id IN ({ph}) AND COALESCE(has_thumb, 0) = 0",
                                    batch,
                                )
                                for row in cur.fetchall():
                                    fid = int(row[0])
                                    applied[fid] = dedup_thumb_candidates[fid]
                                    file_repo._execute_write(
                                        cur,
                                        "UPDATE files SET has_thumb = 1 WHERE id = ?",
                                        (fid,),
                                        score=1,
                                    )
                    return applied

                applied_thumbs = await asyncio.to_thread(_apply_missing_dedup_thumbs)
                new_thumbs_by_file_id.update(applied_thumbs)

        if not missing_hashes:
            return hash_to_file_id, new_thumbs_by_file_id, dedup_count, relay_peer, joined_by_us

        # Lazy join if preview cache originally saw all files present locally, then a file was deleted before import.
        if relay_peer is None:
            if not invite_hash:
                raise ValueError("Relay peer unavailable for missing shared files.")
            self._emit_progress(progress_cb, "joining")
            relay_peer, joined_by_us = await self._resolve_relay_peer(client, invite_hash)

        chunked_missing_hashes = [h for h in missing_hashes if not files_map[h].get("is_forwarded_native")]
        native_missing_hashes = [h for h in missing_hashes if files_map[h].get("is_forwarded_native")]

        flat_ops, new_chunks_by_hash, new_preview_by_hash, remaining_ops = self._plan_chunked_import_ops(
            chunked_missing_hashes, files_map
        )
        completed_files = await self._execute_chunked_forward_batches(
            client, relay_peer, flat_ops, new_chunks_by_hash, new_preview_by_hash, remaining_ops,
            dedup_count, total_unique, dedup_count, progress_cb, rollback_msgs_by_group,
        )

        decoded_thumbs: Dict[str, Optional[bytes]] = {}
        for fhash in chunked_missing_hashes:
            fdata = files_map[fhash]
            if fdata.get("thumb_b64"):
                try:
                    decoded_thumbs[fhash] = base64.b64decode(fdata["thumb_b64"])
                except Exception as exc:
                    logger.warning(f"Failed to decode thumbnail bytes for {fhash}: {exc}")

        newly_created_files, concurrent_existing = await asyncio.to_thread(
            self._insert_chunked_file_rows,
            file_repo, chunked_missing_hashes, files_map, new_preview_by_hash, decoded_thumbs,
        )
        for fhash, existing_fid in concurrent_existing.items():
            hash_to_file_id[fhash] = existing_fid
            dedup_count += 1
        for fhash, new_fid in newly_created_files:
            hash_to_file_id[fhash] = new_fid
            if inserted_file_ids is not None:
                inserted_file_ids.append(new_fid)
            thumb_raw = decoded_thumbs.get(fhash)
            if thumb_raw:
                new_thumbs_by_file_id[new_fid] = thumb_raw

        await self._upload_import_maps(
            client, file_repo, newly_created_files, new_chunks_by_hash, files_map, rollback_msgs_by_group
        )

        if native_missing_hashes:
            completed_files = await self._import_native_forwarded_files(
                client, relay_peer, native_missing_hashes, files_map, file_repo,
                hash_to_file_id, inserted_file_ids, rollback_msgs_by_group, rollback_fwd_keys,
                completed_files, total_unique, dedup_count, progress_cb,
            )

        return hash_to_file_id, new_thumbs_by_file_id, dedup_count, relay_peer, joined_by_us
