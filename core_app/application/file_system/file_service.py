import asyncio
import logging
import os
import sqlite3
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

if TYPE_CHECKING:
    from core_app.application.preview.ports import MediaChunkMetadataPort
    from core_app.core.shared_state import SharedState
    from ..thumbnail.manager import ThumbnailManager

from core_app.core import errors, utils
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository

from core_app.application.file_system.defrag_worker import DefragWorker
from core_app.application.file_system.preview_service import PreviewService
from core_app.application.file_system.trash_service import TrashService

logger = logging.getLogger(__name__)


class FileService:
    """Facade for folder/file browsing, search, item mutations, trash, and previews."""

    def __init__(
        self,
        shared_state: 'SharedState',
        thumb_manager: 'ThumbnailManager',
        buffer=None,
        preview_cache=None,
        metadata_port: Optional['MediaChunkMetadataPort'] = None,
    ):
        self.shared_state = shared_state
        self.preview_service = PreviewService(
            shared_state,
            thumb_manager,
            buffer=buffer,
            preview_cache=preview_cache,
            metadata_port=metadata_port,
        )
        self.defrag_worker = DefragWorker(shared_state, self)
        self.defrag_worker.start()
        self.trash_service = TrashService(shared_state, self.defrag_worker, self._invalidate_deleted_caches)

    # Attribute properties preserve compatibility with tests reassigning caches directly on FileService

    @property
    def thumb_manager(self):
        return self.preview_service.thumb_manager if hasattr(self, 'preview_service') else getattr(self, '_fallback_thumb_manager', None)

    @thumb_manager.setter
    def thumb_manager(self, value) -> None:
        if hasattr(self, 'preview_service'):
            self.preview_service.thumb_manager = value
        else:
            self._fallback_thumb_manager = value

    @property
    def buffer(self):
        return self.preview_service.buffer if hasattr(self, 'preview_service') else getattr(self, '_fallback_buffer', None)

    @buffer.setter
    def buffer(self, value) -> None:
        if hasattr(self, 'preview_service'):
            self.preview_service.buffer = value
        else:
            self._fallback_buffer = value

    @property
    def preview_cache(self):
        return self.preview_service.preview_cache if hasattr(self, 'preview_service') else getattr(self, '_fallback_preview_cache', None)

    @preview_cache.setter
    def preview_cache(self, value) -> None:
        if hasattr(self, 'preview_service'):
            self.preview_service.preview_cache = value
        else:
            self._fallback_preview_cache = value

    @property
    def previewer(self):
        return self.preview_service.previewer if hasattr(self, 'preview_service') else getattr(self, '_fallback_previewer', None)

    @previewer.setter
    def previewer(self, value) -> None:
        if hasattr(self, 'preview_service'):
            self.preview_service.previewer = value
        else:
            self._fallback_previewer = value

    @property
    def text_previewer(self):
        return self.preview_service.text_previewer if hasattr(self, 'preview_service') else getattr(self, '_fallback_text_previewer', None)

    @text_previewer.setter
    def text_previewer(self, value) -> None:
        if hasattr(self, 'preview_service'):
            self.preview_service.text_previewer = value
        else:
            self._fallback_text_previewer = value

    @property
    def _active_preview_downloads(self) -> Dict[int, asyncio.Future]:
        return self.preview_service._active_preview_downloads

    @property
    def _active_doc_downloads(self) -> Dict[tuple, asyncio.Future]:
        return self.preview_service._active_doc_downloads

    # --- Preview & Thumbnail Delegation ---

    async def get_thumbnails(self, folder_id: int, return_file_id_keys: bool = False) -> Dict[str, Any]:
        """Return base64 thumbnails for a folder via PreviewService."""
        return await self.preview_service.get_thumbnails(folder_id, return_file_id_keys=return_file_id_keys)

    async def get_preview(self, map_id: int) -> Dict[str, Any]:
        """Fetch an image preview for map_id via PreviewService."""
        return await self.preview_service.get_preview(map_id)

    async def _ensure_client(self):
        return await utils.ensure_client_connected(self.shared_state)

    async def _download_full_file(self, content_id: int, file_size: int, file_hash: str) -> bytes:
        return await self.preview_service.download_full_file(content_id, file_size, file_hash)

    async def _get_file_info(self, map_id: int) -> dict:
        return await self.preview_service.get_file_info(map_id)

    async def get_preview_file(self, map_id: int) -> dict:
        """Render a document preview for map_id."""
        from core_app.application.preview.document.viewer import DocumentPreviewer
        return await DocumentPreviewer.get_preview(map_id, self)

    async def load_full_document(self, map_id: int) -> dict:
        """Load full converted document bytes for map_id."""
        from core_app.application.preview.document.viewer import DocumentPreviewer
        return await DocumentPreviewer.load_full(map_id, self)

    async def get_preview_text(self, map_id: int) -> dict:
        """Fetch initial paged text preview for map_id."""
        file_info = await self._get_file_info(map_id)
        return await self.text_previewer.get_preview(file_info)

    async def get_text_page(self, map_id: int, page_index: int) -> dict:
        """Fetch a specific page from a cached/streamed text document."""
        file_info = await self._get_file_info(map_id)
        return await self.text_previewer.get_text_page(page_index, file_info)

    async def get_file_extended_details(self, map_id: int) -> Dict[str, Any]:
        """Fetch extended media/document metadata via PreviewService."""
        return await self.preview_service.get_file_extended_details(map_id)

    async def _invalidate_deleted_caches(self, deletion_results: List[Dict[str, Any]]) -> None:
        await self.preview_service.invalidate_deleted_caches(deletion_results)

    def evict_idle_memory_caches(self, max_idle_seconds: float = 300.0) -> int:
        """Evict idle image and text entries from in-memory caches after inactivity."""
        return self.preview_service.evict_idle_memory_caches(max_idle_seconds)

    def clear_memory_caches(self) -> None:
        """Release all in-memory preview caches on logout or shutdown."""
        self.preview_service.clear_memory_caches()

    # --- Trash Delegation ---

    async def delete_items(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Move selected items to Recycle Bin via TrashService."""
        return await self.trash_service.delete_items(items)

    async def restore_items(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Restore trashed items via TrashService."""
        return await self.trash_service.restore_items(items)

    async def delete_items_permanently(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Permanently delete items via TrashService."""
        return await self.trash_service.delete_items_permanently(items)

    async def empty_trash(self) -> Dict[str, Any]:
        """Empty Recycle Bin via TrashService."""
        return await self.trash_service.empty_trash()

    async def get_trash_items(self) -> Dict[str, Any]:
        """List trashed items via TrashService."""
        return await self.trash_service.get_trash_items()

    async def cleanup_expired_trash(self) -> None:
        """Remove expired Recycle Bin items via TrashService."""
        await self.trash_service.cleanup_expired_trash()

    # --- Folder & File Navigation / Mutations ---

    async def get_folder_contents(self, folder_id: int) -> Dict[str, Any]:
        """Fetch folder items and append any currently active upload placeholders."""
        logger.debug(f"Fetching contents for folder_id: {folder_id} from database.")
        try:
            def _sync_db_op():
                db = DatabaseConnection()
                FileRepository(db)
                folder_repo = FolderRepository(db)
                TrashRepository(db)
                contents = folder_repo.get_folder_contents(folder_id)

                from core_app.infrastructure.database.transfer_db.transfer_database import TransferDatabaseConnection
                from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
                tdb = QueueRepository(TransferDatabaseConnection())
                active_uploads = tdb.get_active_uploads(folder_id)

                if active_uploads:
                    now_ts = time.time()
                    for task in active_uploads:
                        file_name = os.path.basename(task['local_path'])
                        if any(f['name'] == file_name for f in contents['files']):
                            continue
                        contents['files'].append({
                            "id": task['task_id'],
                            "name": file_name,
                            "raw_size": task['total_size'],
                            "size": folder_repo._format_size(task['total_size']),
                            "modif_date_ts": now_ts,
                            "modif_date": folder_repo._format_timestamp(now_ts),
                            "isUploading": True,
                            "type": "file"
                        })
                return contents

            return await asyncio.to_thread(_sync_db_op)
        except errors.PathNotFoundError:
            logger.error("Folder does not exist.")
            return {"success": False, "error_code": errors.ErrorCode.PATH_NOT_FOUND}
        except Exception as e:
            logger.error(f"Error getting folder contents for id {folder_id}: {e}", exc_info=True)
            return {"success": False, "error_code": errors.ErrorCode.DB_READ_FAILED}

    def get_folder_tree_data(self) -> List[Dict[str, Any]]:
        """Fetch flat folder tree rows from the in-memory SQLite repository."""
        try:
            return FolderRepository(DatabaseConnection()).get_folder_tree()
        except Exception as e:
            logger.error(f"An error occurred while fetching the folder tree: {e}", exc_info=True)
            return []

    async def get_folder_contents_recursive(self, folder_id: int) -> Dict[str, Any]:
        """Fetch flat recursive contents of a folder for bulk downloads or exports."""
        logger.debug(f"Recursively fetching contents for folder_id: {folder_id}.")
        try:
            def _sync_db_op():
                db = DatabaseConnection()
                FileRepository(db)
                folder_repo = FolderRepository(db)
                TrashRepository(db)
                return folder_repo.get_folder_contents_recursive(folder_id)

            return await asyncio.to_thread(_sync_db_op)
        except Exception as e:
            logger.error(f"Error recursively fetching folder contents for id {folder_id}: {e}", exc_info=True)
            return {"folder_name": "Error", "items": [], "success": False, "error_code": errors.ErrorCode.DB_READ_FAILED}

    async def search_db_items(self, base_folder_id: int, search_term: str, result_signal_emitter: Callable, request_id: str):
        """Stream FTS5 folder/file search batches asynchronously via callback signal."""
        logger.debug(f"Starting streaming search from base_id: {base_folder_id} for term: '{search_term}'")
        cancel_event = threading.Event()

        def progress_callback(batch_results: dict):
            if cancel_event.is_set():
                return
            try:
                result_signal_emitter({'request_id': request_id, 'type': 'batch', 'data': batch_results})
            except Exception as e:
                logger.error(f"Error emitting search results batch: {e}", exc_info=True)

        def db_search_sync():
            try:
                thread_local_db = DatabaseConnection()
                file_repo = FileRepository(thread_local_db)
                file_repo.search_db_items(
                    search_term, base_folder_id, progress_callback, cancel_event=cancel_event
                )
                if not cancel_event.is_set():
                    result_signal_emitter({'request_id': request_id, 'type': 'done'})
                    logger.debug(f"Streaming search completed for request_id: {request_id}.")
            except sqlite3.OperationalError as e:
                logger.error(f"Database FTS5 search failed for request_id {request_id}: {e}")
                if not cancel_event.is_set():
                    result_signal_emitter({'request_id': request_id, 'type': 'error', 'data': {'error_code': errors.ErrorCode.SEARCH_FAILED}})
            except Exception as e:
                logger.error(f"Critical error in background search thread: {e}", exc_info=True)
                if not cancel_event.is_set():
                    result_signal_emitter({'request_id': request_id, 'type': 'error', 'data': {'error_code': errors.ErrorCode.INTERNAL_ERROR}})

        try:
            await asyncio.to_thread(db_search_sync)
        except asyncio.CancelledError:
            cancel_event.set()
            logger.debug(f"Streaming search cancelled for request_id: {request_id}.")
            raise
        except Exception as e:
            logger.error(f"Failed to start background search thread: {e}", exc_info=True)
            result_signal_emitter({'request_id': request_id, 'type': 'error', 'data': {'error_code': errors.ErrorCode.ASYNC_CALL_FAILED}})

    async def create_folder(self, parent_id: int, folder_name: str) -> Dict[str, Any]:
        """Create a new cloud folder under parent_id (local-first; cloud sync queued via SyncManager)."""
        try:
            def _sync_create():
                db = DatabaseConnection()
                FileRepository(db)
                folder_repo = FolderRepository(db)
                TrashRepository(db)
                folder_repo.add_folder(parent_id, folder_name)

            await asyncio.shield(asyncio.to_thread(_sync_create))
            logger.info(f"Successfully created folder '{folder_name}' under parent_id {parent_id}.")
            return {"success": True}
        except errors.ItemAlreadyExistsError as e:
            logger.warning(f"Failed to create folder '{folder_name}': {e}")
            return {"success": False, "error_code": errors.ErrorCode.ITEM_ALREADY_EXISTS}
        except errors.InvalidNameError as e:
            logger.warning(f"Invalid folder name '{folder_name}': {e}")
            return {"success": False, "error_code": errors.ErrorCode.INVALID_OPERATION}
        except Exception:
            logger.error(f"Unknown error creating folder '{folder_name}'.", exc_info=True)
            return {"success": False, "error_code": errors.ErrorCode.INTERNAL_ERROR}

    async def rename_item(self, item_id: int, new_name: str, item_type: str) -> Dict[str, Any]:
        """Rename a folder or file entry (local-first; cloud sync queued via SyncManager)."""
        try:
            def _sync_rename():
                db = DatabaseConnection()
                file_repo = FileRepository(db)
                folder_repo = FolderRepository(db)
                TrashRepository(db)
                if item_type == 'folder':
                    folder_repo.rename_folder(item_id, new_name)
                else:
                    file_repo.rename_file(item_id, new_name)

            await asyncio.shield(asyncio.to_thread(_sync_rename))
            logger.info(f"Successfully renamed {item_type} with id {item_id} to '{new_name}'.")
            return {"success": True}
        except errors.PathNotFoundError as e:
            logger.warning(f"Item not found for rename ({item_id}): {e}")
            return {"success": False, "error_code": errors.ErrorCode.PATH_NOT_FOUND}
        except errors.ItemAlreadyExistsError as e:
            logger.warning(f"Failed to rename item {item_id}: {e}")
            return {"success": False, "error_code": errors.ErrorCode.ITEM_ALREADY_EXISTS}
        except (errors.InvalidNameError, errors.InvalidOperationError) as e:
            logger.warning(f"Invalid rename operation for item {item_id}: {e}")
            return {"success": False, "error_code": errors.ErrorCode.INVALID_OPERATION}
        except Exception:
            logger.error(f"Unknown error renaming item {item_id}.", exc_info=True)
            return {"success": False, "error_code": errors.ErrorCode.INTERNAL_ERROR}

    async def batch_rename_files(self, items: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Atomically rename multiple file entries inside one SQLite batch transaction."""
        try:
            if not isinstance(items, list) or not items:
                return {"success": False, "error_code": errors.ErrorCode.INVALID_OPERATION}

            pairs: List[tuple[int, str]] = []
            for entry in items:
                if not isinstance(entry, dict):
                    return {"success": False, "error_code": errors.ErrorCode.INVALID_OPERATION}
                entry_type = entry.get("type")
                if entry_type is not None and entry_type != "file":
                    return {"success": False, "error_code": errors.ErrorCode.INVALID_OPERATION}
                raw_id = entry.get("id")
                raw_new_name = entry.get("new_name")
                if raw_id is None or isinstance(raw_id, bool) or not isinstance(raw_new_name, str):
                    return {"success": False, "error_code": errors.ErrorCode.INVALID_OPERATION}
                pairs.append((int(raw_id), raw_new_name))

            def _sync_batch_rename() -> List[Dict[str, Any]]:
                db = DatabaseConnection()
                TrashRepository(db)
                return FileRepository(db).batch_rename_files(pairs)

            renamed_entries = await asyncio.shield(asyncio.to_thread(_sync_batch_rename))
            logger.info("Successfully batch-renamed %d file(s).", len(renamed_entries))
            return {"success": True, "renamed": renamed_entries, "count": len(renamed_entries)}
        except errors.PathNotFoundError as e:
            logger.warning(f"Item not found for batch rename: {e}")
            return {"success": False, "error_code": errors.ErrorCode.PATH_NOT_FOUND}
        except errors.ItemAlreadyExistsError as e:
            logger.warning(f"Name collision during batch rename: {e}")
            return {"success": False, "error_code": errors.ErrorCode.ITEM_ALREADY_EXISTS}
        except (errors.InvalidNameError, errors.InvalidOperationError, ValueError, TypeError) as e:
            logger.warning(f"Invalid batch rename operation: {e}")
            return {"success": False, "error_code": errors.ErrorCode.INVALID_OPERATION}
        except Exception:
            logger.error("Unknown error during batch rename.", exc_info=True)
            return {"success": False, "error_code": errors.ErrorCode.INTERNAL_ERROR}

    async def check_name_conflicts(
        self, target_folder_id: int, candidates: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Return file conflicts and auto-skipped identical-hash files (folders merge seamlessly)."""
        try:
            def _sync_check():
                db = DatabaseConnection()
                file_repo = FileRepository(db)
                folder_repo = FolderRepository(db)
                conflicts: List[Dict[str, Any]] = []
                skipped_same_hash: List[Dict[str, Any]] = []

                def _record_file_collision(
                    src_map_id: int | None, dst_map_id: int, name: str, display_name: str
                ) -> None:
                    entry = {
                        "id": src_map_id,
                        "key": f"file:{src_map_id}" if src_map_id is not None else f"file:{name}",
                        "name": name,
                        "display_name": display_name,
                        "type": "file",
                        "existing_id": dst_map_id,
                    }
                    src_details = file_repo.get_file_details(src_map_id) if src_map_id is not None else None
                    dst_details = file_repo.get_file_details(dst_map_id)
                    src_hashes = {
                        h for h in ((src_details or {}).get("hash"), (src_details or {}).get("source_hash")) if h
                    }
                    dst_hashes = {
                        h for h in ((dst_details or {}).get("hash"), (dst_details or {}).get("source_hash")) if h
                    }
                    if src_details and dst_details and src_hashes and (src_hashes & dst_hashes):
                        skipped_same_hash.append(entry)
                    else:
                        conflicts.append(entry)

                recorded_conflict_keys: set[str] = set()

                def _record_unique_collision(
                    src_map_id: int | None, dst_map_id: int, name: str, display_name: str
                ) -> None:
                    key = f"file:{src_map_id}" if src_map_id is not None else f"file:{name}"
                    if key in recorded_conflict_keys:
                        return
                    recorded_conflict_keys.add(key)
                    _record_file_collision(src_map_id, dst_map_id, name, display_name)

                def _scan_folder_conflicts(
                    src_fid: int, dst_fid: int, rel_prefix: str, visited: set[tuple[int, int]]
                ) -> None:
                    pair = (src_fid, dst_fid)
                    if pair in visited:
                        return
                    visited.add(pair)
                    with db._db_lock:
                        cursor = db._get_conn().cursor()
                        cursor.execute("SELECT id, name FROM file_folder_map WHERE folder_id = ?", (src_fid,))
                        child_files = [(int(r["id"]), str(r["name"] or "")) for r in cursor.fetchall()]
                        cursor.execute("SELECT id, name FROM folders WHERE parent_id = ?", (src_fid,))
                        child_folders = [(int(r["id"]), str(r["name"] or "")) for r in cursor.fetchall()]
                    for child_map_id, child_name in child_files:
                        if not child_name:
                            continue
                        dest_map_id = file_repo.find_file_by_name_in_folder(dst_fid, child_name)
                        if dest_map_id is not None:
                            _record_unique_collision(
                                child_map_id, dest_map_id, child_name, f"{rel_prefix}/{child_name}"
                            )
                    for sub_id, sub_name in child_folders:
                        if not sub_name:
                            continue
                        dest_sub_id = folder_repo.find_folder_by_name_in_parent(dst_fid, sub_name)
                        if dest_sub_id is not None:
                            _scan_folder_conflicts(sub_id, dest_sub_id, f"{rel_prefix}/{sub_name}", visited)

                visited_folders: set[tuple[int, int]] = set()
                # Track earlier candidates in the same move batch to catch intra-batch collisions
                # (e.g. moving A/Proj and B/Proj from search results into the same target).
                batch_top_files: dict[str, int] = {}
                batch_folder_roots: dict[str, list[int]] = {}

                def _scan_folder_pair_conflicts(
                    src_fid: int, other_fid: int, rel_prefix: str
                ) -> None:
                    pair = (src_fid, other_fid)
                    if pair in visited_folders:
                        return
                    visited_folders.add(pair)
                    with db._db_lock:
                        cursor = db._get_conn().cursor()
                        cursor.execute("SELECT id, name FROM file_folder_map WHERE folder_id = ?", (src_fid,))
                        child_files = [(int(r["id"]), str(r["name"] or "")) for r in cursor.fetchall()]
                        cursor.execute("SELECT id, name FROM folders WHERE parent_id = ?", (src_fid,))
                        child_folders = [(int(r["id"]), str(r["name"] or "")) for r in cursor.fetchall()]
                    for child_map_id, child_name in child_files:
                        if not child_name:
                            continue
                        other_map_id = file_repo.find_file_by_name_in_folder(other_fid, child_name)
                        if other_map_id is not None and other_map_id != child_map_id:
                            _record_unique_collision(
                                child_map_id, other_map_id, child_name, f"{rel_prefix}/{child_name}"
                            )
                    for sub_id, sub_name in child_folders:
                        if not sub_name:
                            continue
                        other_sub_id = folder_repo.find_folder_by_name_in_parent(other_fid, sub_name)
                        if other_sub_id is not None and other_sub_id != sub_id:
                            _scan_folder_pair_conflicts(sub_id, other_sub_id, f"{rel_prefix}/{sub_name}")

                for cand in candidates or []:
                    if not isinstance(cand, dict):
                        continue
                    name = str(cand.get("name") or "")
                    item_type = str(cand.get("type") or "file")
                    if not name:
                        continue
                    exclude_id = cand.get("id")
                    exclude_int = int(exclude_id) if exclude_id is not None else None
                    if item_type == "folder":
                        existing_folder_id = folder_repo.find_folder_by_name_in_parent(
                            target_folder_id, name, exclude_id=exclude_int
                        )
                        # Same-name folders always merge seamlessly; only nested file collisions are checked.
                        if existing_folder_id is not None and exclude_int is not None:
                            _scan_folder_conflicts(exclude_int, existing_folder_id, name, visited_folders)
                        if exclude_int is not None:
                            for prev_folder_id in batch_folder_roots.get(name, ()):
                                if prev_folder_id != exclude_int:
                                    _scan_folder_pair_conflicts(exclude_int, prev_folder_id, name)
                            batch_folder_roots.setdefault(name, []).append(exclude_int)
                    else:
                        existing_id = file_repo.find_file_by_name_in_folder(
                            target_folder_id, name, exclude_id=exclude_int
                        )
                        if existing_id is not None:
                            _record_unique_collision(exclude_int, existing_id, name, name)
                        elif name in batch_top_files and batch_top_files[name] != exclude_int:
                            _record_unique_collision(exclude_int, batch_top_files[name], name, name)
                        if exclude_int is not None and name not in batch_top_files:
                            batch_top_files[name] = exclude_int
                return conflicts, skipped_same_hash

            conflicts, skipped_same_hash = await asyncio.to_thread(_sync_check)
            return {"success": True, "conflicts": conflicts, "skipped_same_hash": skipped_same_hash}
        except Exception as e:
            logger.error(f"Error checking name conflicts in folder {target_folder_id}: {e}", exc_info=True)
            return {
                "success": False,
                "conflicts": [],
                "skipped_same_hash": [],
                "error_code": errors.ErrorCode.INTERNAL_ERROR,
            }

    async def move_items(
        self,
        items: List[Dict[str, Any]],
        target_folder_id: int,
        conflict_policy: str = "fail",
    ) -> Dict[str, Any]:
        """Move files/folders into target_folder_id with conflict policy and trigger defragmentation checks."""
        from core_app.infrastructure.database.main_db.repositories.file_repository import VALID_CONFLICT_POLICIES

        default_policy = conflict_policy if conflict_policy in VALID_CONFLICT_POLICIES else "fail"
        defrag_folder_ids = None
        try:
            def _sync_move():
                db = DatabaseConnection()
                file_repo = FileRepository(db)
                folder_repo = FolderRepository(db)
                old_parents = set()
                counts = {"moved": 0, "renamed": 0, "overwritten": 0, "merged": 0, "skipped": 0}
                with db.batch_write():
                    conn = db._get_conn()
                    cursor = conn.cursor()
                    for item in items:
                        item_id, item_type = item['id'], item['type']
                        raw_item_policy = item.get("conflict_policy") or default_policy
                        item_policy = raw_item_policy if raw_item_policy in VALID_CONFLICT_POLICIES else "fail"
                        parent_col = "parent_id" if item_type == 'folder' else "folder_id"
                        table_name = "folders" if item_type == 'folder' else "file_folder_map"
                        cursor.execute(f"SELECT {parent_col} FROM {table_name} WHERE id = ?", (item_id,))
                        row = cursor.fetchone()
                        if row and row[parent_col] is not None:
                            old_parents.add(row[parent_col])
                        if item_type == 'folder':
                            raw_file_policies = item.get("file_conflict_policies")
                            file_policies: dict[int, str] | None = None
                            if isinstance(raw_file_policies, dict):
                                file_policies = {}
                                for k, v in raw_file_policies.items():
                                    try:
                                        key_id = int(k)
                                    except (TypeError, ValueError):
                                        continue
                                    val = str(v)
                                    if val in VALID_CONFLICT_POLICIES:
                                        file_policies[key_id] = val
                            outcome = folder_repo.move_folder(
                                item_id,
                                target_folder_id,
                                conflict_policy=item_policy,
                                file_conflict_policies=file_policies,
                            )
                        else:
                            outcome = file_repo.move_file(item_id, target_folder_id, conflict_policy=item_policy)
                        if outcome in counts:
                            counts[outcome] += 1
                    extra_ids = []
                    if counts["overwritten"] > 0 or counts["merged"] > 0:
                        cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'Recycle Bin' LIMIT 1")
                        rb_row = cursor.fetchone()
                        if rb_row is not None:
                            extra_ids.append(int(rb_row['id']))
                return list(old_parents) + extra_ids, counts

            defrag_folder_ids, counts = await asyncio.shield(asyncio.to_thread(_sync_move))
            return {
                "success": True,
                "moved": counts["moved"] + counts["renamed"],
                "renamed": counts["renamed"],
                "overwritten": counts["overwritten"],
                "merged": counts["merged"],
                "skipped": counts["skipped"],
            }
        except errors.PathNotFoundError as e:
            logger.error(f"Exception: {e}")
            return {"success": False, "error_code": errors.ErrorCode.PATH_NOT_FOUND}
        except errors.ItemAlreadyExistsError as e:
            logger.warning(f"Item already exists during move: {e}")
            return {"success": False, "error_code": errors.ErrorCode.ITEM_ALREADY_EXISTS}
        except (errors.InvalidNameError, errors.InvalidOperationError) as e:
            logger.warning(f"Invalid move operation: {e}")
            return {"success": False, "error_code": errors.ErrorCode.INVALID_OPERATION}
        except Exception as e:
            logger.error(f"Unknown error moving items: {e}", exc_info=True)
            return {"success": False, "error_code": errors.ErrorCode.INTERNAL_ERROR}
        finally:
            if defrag_folder_ids is not None:
                self.defrag_worker.evaluate_folders(defrag_folder_ids + [target_folder_id])

    def get_all_audio_files_sync(self) -> Dict[str, Any]:
        """Synchronously return all active cloud audio files with folder metadata."""
        try:
            items = FileRepository(DatabaseConnection()).get_all_audio_files()
            return {"success": True, "items": items}
        except Exception as e:
            logger.error(f"Error fetching all audio files: {e}", exc_info=True)
            return {"success": False, "items": [], "error_code": errors.ErrorCode.DB_READ_FAILED}
