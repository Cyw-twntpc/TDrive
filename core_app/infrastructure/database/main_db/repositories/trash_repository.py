import os
import logging
import sqlite3
import time
import datetime
from core_app.core import errors
from core_app.core.settings_manager import get_localized_text
from core_app.infrastructure.database.main_db.database import FOLDER_TYPE_SHARED_ROOT
from .base_repository import BaseRepository


logger = logging.getLogger(__name__)

class TrashRepository(BaseRepository):
    TRASH_RETENTION_DAYS = 30

    def remove_file(self, map_id: int) -> dict | None:
        with self.db.transaction() as conn:
            cursor = conn.cursor()
                
            cursor.execute("""
                SELECT m.folder_id, m.file_id, f.size, f.preview_msg_id, f.map_msg_id, f.forward_key,
                       f.thumb_pack_msg_id
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                WHERE m.id = ?
            """, (map_id,))
            
            map_info = cursor.fetchone()
            if not map_info:
                return None
            
            folder_id = map_info['folder_id']
            file_id = map_info['file_id']
            size = map_info['size']
            used_map_msg_id = map_info['map_msg_id']
            forward_key = map_info['forward_key']

            self._execute_write(cursor, "DELETE FROM file_folder_map WHERE id = ?", (map_id,), score=5)
            self._execute_write(cursor, "DELETE FROM trash_metadata WHERE item_id = ? AND item_type = 'file'", (map_id,), score=0)
            
            self._update_folder_size_recursively(cursor, folder_id, -size)
            
            cursor.execute("SELECT 1 FROM file_folder_map WHERE file_id = ?", (file_id,))
            still_referenced = cursor.fetchone() is not None

            result = {
                "orphan": False, 
                "file_id": file_id, 
                "map_msg_id": used_map_msg_id,
                "parent_id": folder_id,
                "msg_ids_to_delete": [],
                "map_msg_id_to_delete": None,
                "forward_keys_to_delete": [],
            }

            if not still_referenced:
                result["orphan"] = True
                if map_info['thumb_pack_msg_id'] is not None:
                    result["affected_thumb_pack_ids"] = [int(map_info['thumb_pack_msg_id'])]
                if map_info['preview_msg_id']:
                    result['msg_ids_to_delete'].append(map_info['preview_msg_id'])
                
                self._execute_write(cursor, "DELETE FROM files WHERE id = ?", (file_id,), score=1)
                
                if used_map_msg_id:
                    result["map_msg_id_to_delete"] = used_map_msg_id

                if forward_key:
                    cursor.execute("SELECT 1 FROM files WHERE forward_key = ? LIMIT 1", (forward_key,))
                    if cursor.fetchone() is None:
                        result["forward_keys_to_delete"].append(str(forward_key))

            return result

    def _batch_lock_or_write(self):
        """Use batch_write when supported by db connection to coalesce fsyncs."""
        return self.db.batch_write() if hasattr(self.db, 'batch_write') else self._db_lock

    def remove_folder(self, folder_id: int) -> list:
        with self._batch_lock_or_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                
                cursor.execute(
                    "SELECT parent_id, total_size, thumbs_db_msg_id, COALESCE(folder_type, 'normal') as folder_type FROM folders WHERE id = ?",
                    (folder_id,),
                )
                folder_info = cursor.fetchone()
                if not folder_info: return []
                if folder_info['parent_id'] is None or folder_info['folder_type'] == FOLDER_TYPE_SHARED_ROOT:
                    raise errors.InvalidOperationError(
                        get_localized_text("errors.CANNOT_DELETE_SYSTEM_FOLDER", "Cannot delete system root folder.")
                    )

                # Get all sub-folders
                get_descendants = """
                WITH RECURSIVE folder_hierarchy(id) AS (
                    SELECT ?
                    UNION ALL
                    SELECT f.id FROM folders f JOIN folder_hierarchy fh ON f.parent_id = fh.id
                )
                SELECT id FROM folder_hierarchy;
                """
                cursor.execute(get_descendants, (folder_id,))
                all_folder_ids = list(dict.fromkeys(row['id'] for row in cursor.fetchall()))
                if not all_folder_ids:
                    all_folder_ids = [folder_id]

                def _chunks(seq, size=900):
                    for i in range(0, len(seq), size):
                        yield seq[i:i + size]

                # Map folder_id -> thumbs_db_msg_id for all descendant folders (chunked)
                thumbs_by_folder: dict[int, int] = {}
                for batch in _chunks(all_folder_ids):
                    f_ph = ','.join(['?'] * len(batch))
                    cursor.execute(f"SELECT id, thumbs_db_msg_id FROM folders WHERE id IN ({f_ph})", batch)
                    for row in cursor.fetchall():
                        if row['thumbs_db_msg_id'] and row['thumbs_db_msg_id'] != 0:
                            thumbs_by_folder[row['id']] = row['thumbs_db_msg_id']

                # Find all files in these folders (Need map_ids for trash cleanup)
                map_ids: list[int] = []
                files_by_id: dict[int, sqlite3.Row] = {}
                for batch in _chunks(all_folder_ids):
                    f_ph = ','.join(['?'] * len(batch))
                    cursor.execute(f"SELECT id FROM file_folder_map WHERE folder_id IN ({f_ph})", batch)
                    map_ids.extend(row['id'] for row in cursor.fetchall())
                    cursor.execute(
                        f"SELECT m.file_id, f.size, f.preview_msg_id, f.map_msg_id, f.forward_key, "
                        f"f.thumb_pack_msg_id "
                        f"FROM file_folder_map m JOIN files f ON m.file_id = f.id "
                        f"WHERE m.folder_id IN ({f_ph})",
                        batch,
                    )
                    for row in cursor.fetchall():
                        files_by_id.setdefault(row['file_id'], row)

                results = []

                # Delete maps (Path mappings)
                for batch in _chunks(all_folder_ids):
                    f_ph = ','.join(['?'] * len(batch))
                    self._execute_write(cursor, f"DELETE FROM file_folder_map WHERE folder_id IN ({f_ph})", batch, score=5)

                # Clean up Trash Metadata for these files
                for batch in _chunks(map_ids):
                    m_ph = ','.join(['?'] * len(batch))
                    self._execute_write(cursor, f"DELETE FROM trash_metadata WHERE item_type = 'file' AND item_id IN ({m_ph})", batch, score=0)

                # Set-based orphan check & batch delete instead of per-file N+1 queries
                orphan_ids: list[int] = []
                unique_file_ids = list(files_by_id.keys())
                for batch in _chunks(unique_file_ids):
                    id_ph = ','.join(['?'] * len(batch))
                    cursor.execute(
                        f"SELECT id FROM files WHERE id IN ({id_ph}) "
                        f"AND NOT EXISTS (SELECT 1 FROM file_folder_map WHERE file_id = files.id)",
                        batch,
                    )
                    orphan_ids.extend(row['id'] for row in cursor.fetchall())

                for batch in _chunks(orphan_ids):
                    id_ph = ','.join(['?'] * len(batch))
                    self._execute_write(cursor, f"DELETE FROM files WHERE id IN ({id_ph})", batch, score=len(batch))

                candidate_fwd_keys = list(
                    dict.fromkeys(
                        str(files_by_id[fid]['forward_key'])
                        for fid in orphan_ids
                        if files_by_id[fid]['forward_key']
                    )
                )
                still_referenced_fwd_keys: set[str] = set()
                for batch in _chunks(candidate_fwd_keys):
                    r_ph = ','.join(['?'] * len(batch))
                    cursor.execute(
                        f"SELECT DISTINCT forward_key FROM files WHERE forward_key IN ({r_ph})",
                        batch,
                    )
                    still_referenced_fwd_keys.update(str(row['forward_key']) for row in cursor.fetchall())
                orphan_fwd_keys = [fk for fk in candidate_fwd_keys if fk not in still_referenced_fwd_keys]

                # Preserve cloud thumbs.db messages still referenced by surviving files outside this deleted subtree
                protected_thumb_folders: set[int] = set()
                for batch in _chunks(all_folder_ids):
                    f_ph = ','.join(['?'] * len(batch))
                    cursor.execute(
                        f"SELECT DISTINCT thumb_src_folder_id FROM files WHERE thumb_src_folder_id IN ({f_ph})",
                        batch,
                    )
                    protected_thumb_folders.update(row['thumb_src_folder_id'] for row in cursor.fetchall())

                msgs_to_delete = list(
                    dict.fromkeys(
                        mid for fid, mid in thumbs_by_folder.items() if fid not in protected_thumb_folders
                    )
                )
                if msgs_to_delete:
                    results.append({"msg_ids_to_delete": msgs_to_delete, "parent_id": folder_info['parent_id']})

                emitted_fwd_keys: set[str] = set()
                for fid in orphan_ids:
                    finfo = files_by_id[fid]
                    fwd_key = finfo['forward_key']
                    fwd_list = []
                    if (
                        fwd_key
                        and str(fwd_key) in orphan_fwd_keys
                        and str(fwd_key) not in emitted_fwd_keys
                    ):
                        emitted_fwd_keys.add(str(fwd_key))
                        fwd_list.append(str(fwd_key))
                    res = {
                        "orphan": True,
                        "file_id": fid,
                        "msg_ids_to_delete": [],
                        "map_msg_id_to_delete": finfo['map_msg_id'],
                        "forward_keys_to_delete": fwd_list,
                    }
                    if finfo['preview_msg_id']:
                        res['msg_ids_to_delete'].append(finfo['preview_msg_id'])
                    if finfo['thumb_pack_msg_id'] is not None:
                        res['affected_thumb_pack_ids'] = [int(finfo['thumb_pack_msg_id'])]
                    results.append(res)

                # Delete folders (reverse BFS order deletes leaves first) and descendant trash_metadata
                for batch in _chunks(list(reversed(all_folder_ids))):
                    f_ph = ','.join(['?'] * len(batch))
                    self._execute_write(cursor, f"DELETE FROM trash_metadata WHERE item_type = 'folder' AND item_id IN ({f_ph})", batch, score=0)
                    self._execute_write(cursor, f"DELETE FROM folders WHERE id IN ({f_ph})", batch, score=20)

                if folder_info['parent_id']:
                    self._update_folder_size_recursively(cursor, folder_info['parent_id'], -folder_info['total_size'])
                
                return results

    def soft_delete_item(self, item_id: int, item_type: str):
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                recycle_bin_id = self._get_recycle_bin_id(cursor)
                
                if item_type == 'folder':
                    cursor.execute("SELECT parent_id, name, total_size, COALESCE(folder_type, 'normal') as folder_type FROM folders WHERE id = ?", (item_id,))
                    info = cursor.fetchone()
                else:
                    cursor.execute("""
                        SELECT m.folder_id as parent_id, m.name, f.size as total_size, NULL as folder_type 
                        FROM file_folder_map m JOIN files f ON m.file_id = f.id WHERE m.id = ?
                    """, (item_id,))
                    info = cursor.fetchone()

                if not info: raise errors.PathNotFoundError(f"Item {item_id} not found.")

                if item_type == 'folder' and (item_id == recycle_bin_id or info['parent_id'] is None or info['folder_type'] == FOLDER_TYPE_SHARED_ROOT):
                    raise errors.InvalidOperationError(
                        get_localized_text("errors.CANNOT_DELETE_SYSTEM_FOLDER", "Cannot delete system root folder.")
                    )
                
                if self._is_item_in_trash(cursor, item_id, item_type, folder_id=info['parent_id']):
                    raise errors.InvalidOperationError(
                        get_localized_text("errors.ITEM_ALREADY_IN_TRASH", "Item is already in the Recycle Bin.")
                    )

                self._execute_write(cursor, """
                    INSERT OR REPLACE INTO trash_metadata (item_id, item_type, original_parent_id, original_name, trashed_date)
                    VALUES (?, ?, ?, ?, ?)
                """, (item_id, item_type, info['parent_id'], info['name'], time.time()), score=5)
                
                timestamp_suffix = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
                base_deleted_name = f"{info['name']}_deleted_{timestamp_suffix}_{item_id}"
                new_name = base_deleted_name
                dup_counter = 0
                while True:
                    try:
                        self._check_name_collision(cursor, recycle_bin_id, new_name, item_type, exclude_id=item_id)
                        break
                    except errors.ItemAlreadyExistsError:
                        dup_counter += 1
                        new_name = f"{base_deleted_name}_{dup_counter}"
                
                if item_type == 'folder':
                    self._execute_write(cursor, "UPDATE folders SET parent_id = ?, name = ?, modif_date = ? WHERE id = ?", 
                                   (recycle_bin_id, new_name, time.time(), item_id), score=1)
                else:
                    self._execute_write(cursor, "UPDATE file_folder_map SET folder_id = ?, name = ?, modif_date = ? WHERE id = ?", 
                                   (recycle_bin_id, new_name, time.time(), item_id), score=1)
                    cursor.execute("SELECT file_id FROM file_folder_map WHERE id = ?", (item_id,))
                    f_id = cursor.fetchone()['file_id']
                    
                    cursor.execute(
                        "SELECT thumb_src_folder_id, thumb_pack_msg_id FROM files WHERE id = ?",
                        (f_id,),
                    )
                    src_row = cursor.fetchone()
                    if src_row['thumb_src_folder_id'] is None and src_row['thumb_pack_msg_id'] is None:
                        self._execute_write(cursor, "UPDATE files SET thumb_src_folder_id = ? WHERE id = ?", (info['parent_id'], f_id), score=1)
                                   
                self._update_folder_size_recursively(cursor, info['parent_id'], -info['total_size'])
                self._update_folder_size_recursively(cursor, recycle_bin_id, info['total_size'])

    @staticmethod
    def _is_folder_active(cursor, folder_id: int, recycle_bin_id: int) -> bool:
        """Return True iff folder_id exists and neither it nor any ancestor is trashed or Recycle Bin."""
        visited = set()
        curr_id = folder_id
        while curr_id is not None:
            if curr_id in visited or curr_id == recycle_bin_id:
                return False
            visited.add(curr_id)
            cursor.execute(
                "SELECT 1 FROM trash_metadata WHERE item_id = ? AND item_type = 'folder' LIMIT 1",
                (curr_id,),
            )
            if cursor.fetchone() is not None:
                return False
            cursor.execute("SELECT parent_id FROM folders WHERE id = ?", (curr_id,))
            row = cursor.fetchone()
            if row is None:
                return False
            curr_id = row['parent_id']
        return True

    def restore_item(self, item_id: int, item_type: str):
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT original_parent_id, original_name FROM trash_metadata WHERE item_id = ? AND item_type = ?", (item_id, item_type))
                meta = cursor.fetchone()
                if not meta: raise errors.PathNotFoundError("Metadata not found")
                
                recycle_bin_id = self._get_recycle_bin_id(cursor)
                original_parent_id = meta['original_parent_id']
                target_name = meta['original_name']
                
                if not self._is_folder_active(cursor, original_parent_id, recycle_bin_id):
                    cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
                    original_parent_id = cursor.fetchone()['id']
                
                base_name = target_name
                ext = ""
                if item_type == 'file' and '.' in base_name:
                    base_name, ext = os.path.splitext(target_name)
                
                counter = 0
                while True:
                    try:
                        self._check_name_collision(cursor, original_parent_id, target_name, item_type, exclude_id=item_id)
                        break
                    except errors.ItemAlreadyExistsError:
                        counter += 1
                        target_name = f"{base_name} ({counter}){ext}"
                
                recycle_bin_id = self._get_recycle_bin_id(cursor)
                
                if item_type == 'folder':
                    cursor.execute("SELECT total_size FROM folders WHERE id = ?", (item_id,))
                    size_row = cursor.fetchone()
                    if not size_row:
                        raise errors.PathNotFoundError(f"Folder {item_id} not found")
                    size = size_row['total_size']
                    self._execute_write(cursor, "UPDATE folders SET parent_id = ?, name = ?, modif_date = ? WHERE id = ?", 
                                   (original_parent_id, target_name, time.time(), item_id), score=5)
                else:
                    cursor.execute("""
                        SELECT f.size FROM file_folder_map m JOIN files f ON m.file_id = f.id WHERE m.id = ?
                    """, (item_id,))
                    size_row = cursor.fetchone()
                    if not size_row:
                        raise errors.PathNotFoundError(f"File {item_id} not found")
                    size = size_row['size']
                    self._execute_write(cursor, "UPDATE file_folder_map SET folder_id = ?, name = ?, modif_date = ? WHERE id = ?", 
                                   (original_parent_id, target_name, time.time(), item_id), score=5)
                
                self._execute_write(cursor, "DELETE FROM trash_metadata WHERE item_id = ? AND item_type = ?", (item_id, item_type), score=1)
                self._update_folder_size_recursively(cursor, recycle_bin_id, -size)
                self._update_folder_size_recursively(cursor, original_parent_id, size)
                return target_name

    def get_trashed_items(self) -> dict:
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            recycle_bin_id = self._get_recycle_bin_id(cursor)

            cursor.execute("""
                SELECT f.id, tm.original_name as name, f.total_size, tm.trashed_date, f.name as physical_name, tm.original_parent_id, tm.trashed_date as trashed_date_ts
                FROM folders f
                JOIN trash_metadata tm ON f.id = tm.item_id AND tm.item_type = 'folder'
                WHERE f.parent_id = ?
            """, (recycle_bin_id,))
            folder_rows = cursor.fetchall()

            cursor.execute("""
                SELECT m.id, tm.original_name as name, f.size, tm.trashed_date, tm.original_parent_id, tm.trashed_date as trashed_date_ts
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                JOIN trash_metadata tm ON m.id = tm.item_id AND tm.item_type = 'file'
                WHERE m.folder_id = ?
            """, (recycle_bin_id,))
            file_rows = cursor.fetchall()

        am_pm = self._get_time_period_labels()
        folders = [
            {
                "id": row['id'],
                "name": row['name'],
                "raw_size": row['total_size'],
                "size": self._format_size(row['total_size']),
                "trashed_date": self._format_timestamp(row['trashed_date'], am_pm=am_pm),
                "trashed_date_ts": row['trashed_date_ts'],
                "original_parent_id": row['original_parent_id'],
                "type": "folder"
            }
            for row in folder_rows
        ]
        files = [
            {
                "id": row['id'],
                "name": row['name'],
                "raw_size": row['size'],
                "size": self._format_size(row['size']),
                "trashed_date": self._format_timestamp(row['trashed_date'], am_pm=am_pm),
                "trashed_date_ts": row['trashed_date_ts'],
                "original_parent_id": row['original_parent_id'],
                "type": "file"
            }
            for row in file_rows
        ]
        return {"folders": folders, "files": files, "recycle_bin_id": recycle_bin_id}

    def empty_trash(self) -> list:
        with self._batch_lock_or_write():
            conn = self._get_conn()
            cursor = conn.cursor()
            recycle_id = self._get_recycle_bin_id(cursor)
            
            cursor.execute("SELECT id FROM folders WHERE parent_id = ?", (recycle_id,))
            f_ids = [r['id'] for r in cursor.fetchall()]
            cursor.execute("SELECT id FROM file_folder_map WHERE folder_id = ?", (recycle_id,))
            m_ids = [r['id'] for r in cursor.fetchall()]
            
            results = []
            for fid in f_ids:
                results.extend(self.remove_folder(fid))
            for mid in m_ids:
                res = self.remove_file(mid)
                if res: results.append(res)
                
            return results

    def get_expired_items(self) -> list:
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cutoff_date = time.time() - (self.TRASH_RETENTION_DAYS * 86400)
            cursor.execute("SELECT item_id, item_type FROM trash_metadata WHERE trashed_date < ?", (cutoff_date,))
            rows = cursor.fetchall()
            return [{'id': row['item_id'], 'type': row['item_type']} for row in rows]

