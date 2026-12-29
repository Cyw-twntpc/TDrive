import logging
import time
from typing import Optional
from core_app.core import errors
from core_app.core.settings_manager import get_localized_text
from core_app.infrastructure.database.main_db.database import (
    FOLDER_TYPE_NORMAL,
    FOLDER_TYPE_SHARED_ROOT,
    SHARED_ROOT_INTERNAL_NAME,
)
from .base_repository import BaseRepository


logger = logging.getLogger(__name__)

class FolderRepository(BaseRepository):
    def get_folder_contents(
        self, folder_id: int, limit: Optional[int] = None, offset: int = 0
    ) -> dict:
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()

            cursor.execute(
                "SELECT id, name, parent_id, COALESCE(folder_type, 'normal') as folder_type, icon_data FROM folders WHERE id = ?",
                (folder_id,),
            )
            current_folder_row = cursor.fetchone()
            if not current_folder_row:
                raise errors.PathNotFoundError(f"Folder {folder_id} not found.")

            # Fetch full breadcrumb trail in a single recursive CTE instead of per-ancestor queries
            cursor.execute("""
                WITH RECURSIVE ancestors(id, name, parent_id, folder_type, icon_data, depth) AS (
                    SELECT id, name, parent_id, COALESCE(folder_type, 'normal'), icon_data, 0
                    FROM folders WHERE id = ?
                    UNION ALL
                    SELECT f.id, f.name, f.parent_id, COALESCE(f.folder_type, 'normal'), f.icon_data, a.depth + 1
                    FROM folders f
                    JOIN ancestors a ON a.parent_id = f.id
                )
                SELECT id, name, folder_type, icon_data FROM ancestors ORDER BY depth DESC
            """, (folder_id,))
            ancestor_rows = cursor.fetchall()

            cursor.execute(
                """
                SELECT id, name, total_size, modif_date, thumbs_db_msg_id,
                       COALESCE(folder_type, 'normal') as folder_type, icon_data
                FROM folders
                WHERE parent_id = ?
                ORDER BY CASE WHEN COALESCE(folder_type, 'normal') = ? THEN 1 ELSE 0 END ASC,
                         name COLLATE NOCASE ASC, id ASC
                """,
                (folder_id, FOLDER_TYPE_SHARED_ROOT),
            )
            folder_rows = cursor.fetchall()

            cursor.execute("""
                SELECT m.id, m.name, f.size, m.modif_date, f.preview_msg_id, f.forward_key
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                WHERE m.folder_id = ?
                ORDER BY m.name COLLATE NOCASE ASC, m.id ASC
            """, (folder_id,))
            file_rows = cursor.fetchall()

        if limit is not None:
            safe_limit = max(0, int(limit))
            safe_offset = max(0, int(offset))
            total_folders = len(folder_rows)
            folder_start = min(safe_offset, total_folders)
            folder_end = min(safe_offset + safe_limit, total_folders)
            folder_rows = folder_rows[folder_start:folder_end]

            remaining_limit = max(0, safe_limit - len(folder_rows))
            file_offset = max(0, safe_offset - total_folders)
            file_rows = file_rows[file_offset:file_offset + remaining_limit]

        # Resolve AM/PM labels once and format rows outside _db_lock
        am_pm = self._get_time_period_labels()
        path_info = [
            {
                "id": r['id'],
                "name": r['name'],
                "folder_type": r['folder_type'],
                "icon_data": r['icon_data'],
            }
            for r in ancestor_rows
        ]
        current_folder = {
            "id": current_folder_row['id'],
            "name": current_folder_row['name'],
            "parent_id": current_folder_row['parent_id'],
            "folder_type": current_folder_row['folder_type'],
            "icon_data": current_folder_row['icon_data'],
            "path": path_info
        }

        folders = [
            {
                "id": row['id'], "name": row['name'], "raw_size": row['total_size'],
                "size": self._format_size(row['total_size']),
                "modif_date_ts": float(row['modif_date'] or 0),
                "modif_date": self._format_timestamp(row['modif_date'], am_pm=am_pm),
                "thumbs_db_msg_id": row['thumbs_db_msg_id'],
                "folder_type": row['folder_type'],
                "icon_data": row['icon_data'],
            }
            for row in folder_rows
        ]
        files = [
            {
                "id": row['id'], "name": row['name'], "raw_size": row['size'],
                "size": self._format_size(row['size']),
                "modif_date_ts": float(row['modif_date'] or 0),
                "modif_date": self._format_timestamp(row['modif_date'], am_pm=am_pm),
                "preview_msg_id": row['preview_msg_id'],
                "forward_key": row['forward_key'],
            }
            for row in file_rows
        ]

        return {
            "success": True,
            "folders": folders,
            "files": files,
            "current_folder": current_folder
        }

    def get_folder_tree(self) -> list:
        """Return active folders in the tree, excluding Recycle Bin and any trashed subtrees."""
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute(
                """
                WITH RECURSIVE active_folders(id, parent_id, name, folder_type, icon_data) AS (
                    SELECT id, parent_id, name, COALESCE(folder_type, 'normal') as folder_type, icon_data
                    FROM folders
                    WHERE parent_id IS NULL AND name != 'Recycle Bin'
                    UNION ALL
                    SELECT f.id, f.parent_id, f.name, COALESCE(f.folder_type, 'normal') as folder_type, f.icon_data
                    FROM folders f
                    JOIN active_folders af ON f.parent_id = af.id
                )
                SELECT id, parent_id, name, folder_type, icon_data
                FROM active_folders
                ORDER BY name COLLATE NOCASE
                """
            )
            return [dict(row) for row in cursor.fetchall()]

    def add_folder(self, parent_id, name, folder_type: str = FOLDER_TYPE_NORMAL, icon_data: Optional[str] = None):
        if not self._is_valid_item_name(name):
            raise errors.InvalidNameError(
                get_localized_text("errors.INVALID_FOLDER_NAME", "Folder name '{name}' contains invalid characters.").format(name=name)
            )
        
        with self.db.transaction() as conn:
            cursor = conn.cursor()
            if self._is_folder_in_trash(cursor, parent_id):
                raise errors.InvalidOperationError(
                    get_localized_text("errors.CANNOT_CREATE_FOLDER_IN_TRASH", "Cannot create folders inside the Recycle Bin.")
                )

            self._check_name_collision(cursor, parent_id, name, 'folder')

            self._execute_write(
                cursor,
                "INSERT INTO folders (parent_id, name, modif_date, total_size, folder_type, icon_data) VALUES (?, ?, ?, ?, ?, ?)",
                (parent_id, name, time.time(), 0, folder_type or FOLDER_TYPE_NORMAL, icon_data),
                score=2,
            )
            return cursor.lastrowid

    def get_shared_root_id(self) -> int:
        """Return the ID of the dedicated imported-shares root folder, creating it under TDrive if missing."""
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM folders WHERE folder_type = ? LIMIT 1", (FOLDER_TYPE_SHARED_ROOT,))
            row = cursor.fetchone()
            if row:
                return row['id']

            cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive' LIMIT 1")
            root_row = cursor.fetchone()
            if not root_row:
                raise errors.PathNotFoundError("TDrive root folder not found.")
            tdrive_root_id = root_row['id']
            with self.db.transaction() as tx_conn:
                tx_cursor = tx_conn.cursor()
                self._execute_write(
                    tx_cursor,
                    "INSERT INTO folders (parent_id, name, modif_date, total_size, folder_type, icon_data) VALUES (?, ?, ?, ?, ?, ?)",
                    (tdrive_root_id, SHARED_ROOT_INTERNAL_NAME, time.time(), 0, FOLDER_TYPE_SHARED_ROOT, None),
                    score=1,
                )
                return tx_cursor.lastrowid

    def ensure_unique_folder_name(self, parent_id: int, desired_name: str) -> str:
        """Return a collision-free folder name under parent_id by appending (N) if necessary."""
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            candidate = desired_name
            counter = 1
            while True:
                cursor.execute("SELECT 1 FROM folders WHERE parent_id = ? AND name = ? LIMIT 1", (parent_id, candidate))
                if cursor.fetchone() is None:
                    return candidate
                counter += 1
                candidate = f"{desired_name} ({counter})"

    def rename_folder(self, folder_id: int, new_name: str):
        if not self._is_valid_item_name(new_name): raise errors.InvalidNameError(f"Invalid name '{new_name}'")
        with self.db.transaction() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT parent_id, name, COALESCE(folder_type, 'normal') as folder_type FROM folders WHERE id = ?", (folder_id,))
            info = cursor.fetchone()
            if not info: raise errors.PathNotFoundError(f"Folder {folder_id} not found")
            if (info['parent_id'] is None and info['name'] in ('TDrive', 'Recycle Bin')) or info['folder_type'] == FOLDER_TYPE_SHARED_ROOT:
                raise errors.InvalidOperationError(
                    get_localized_text("errors.CANNOT_MODIFY_SYSTEM_FOLDER", "Cannot modify system root folder.")
                )
            if self._is_item_in_trash(cursor, folder_id, 'folder'):
                raise errors.InvalidOperationError(
                    get_localized_text("errors.CANNOT_MODIFY_TRASHED_ITEM", "Cannot modify items inside Recycle Bin.")
                )
            self._check_name_collision(cursor, info['parent_id'], new_name, 'folder', exclude_id=folder_id)
            self._execute_write(cursor, "UPDATE folders SET name = ?, modif_date = ? WHERE id = ?", (new_name, time.time(), folder_id), score=1)

    def find_folder_by_name_in_parent(
        self, parent_id: int, name: str, exclude_id: int | None = None
    ) -> int | None:
        """Return the folders.id of a same-name sibling folder under parent_id, or None."""
        with self._db_lock:
            cursor = self._get_conn().cursor()
            if exclude_id is not None:
                cursor.execute(
                    "SELECT id FROM folders WHERE parent_id = ? AND name = ? AND id != ? LIMIT 1",
                    (parent_id, name, exclude_id),
                )
            else:
                cursor.execute(
                    "SELECT id FROM folders WHERE parent_id = ? AND name = ? LIMIT 1",
                    (parent_id, name),
                )
            row = cursor.fetchone()
            return int(row["id"]) if row else None

    @staticmethod
    def _resolve_unique_folder_name_with_cursor(cursor, parent_id: int, desired_name: str) -> str:
        """Pick a collision-free folder name under parent_id using 'name (2)' numbering."""
        candidate = desired_name
        counter = 1
        while True:
            cursor.execute("SELECT 1 FROM folders WHERE parent_id = ? AND name = ? LIMIT 1", (parent_id, candidate))
            if cursor.fetchone() is None:
                return candidate
            counter += 1
            candidate = f"{desired_name} ({counter})"

    def _merge_folder_into_existing(
        self,
        cursor,
        src_folder_id: int,
        dest_folder_id: int,
        old_parent_id: int,
        conflict_policy: str,
        file_conflict_policies: dict[int, str] | None = None,
    ) -> None:
        """Recursively merge all children of src_folder_id into dest_folder_id, keeping skipped items intact."""
        from .file_repository import FileRepository, VALID_CONFLICT_POLICIES

        normalized_policies: dict[int, str] | None = None
        if file_conflict_policies is not None:
            normalized_policies = {}
            for raw_key, raw_val in file_conflict_policies.items():
                try:
                    key_id = int(raw_key)
                except (TypeError, ValueError):
                    continue
                val = str(raw_val)
                if val in VALID_CONFLICT_POLICIES:
                    normalized_policies[key_id] = val

        file_repo = FileRepository(self.db)
        cursor.execute("SELECT id FROM file_folder_map WHERE folder_id = ?", (src_folder_id,))
        child_files = [int(row['id']) for row in cursor.fetchall()]
        for child_map_id in child_files:
            # When explicit per-file decisions were provided, fail closed on unlisted collisions
            # instead of silently overwriting a file that appeared after pre-check.
            child_policy = (
                normalized_policies.get(child_map_id, "fail")
                if normalized_policies is not None
                else conflict_policy
            )
            file_repo.move_file(child_map_id, dest_folder_id, conflict_policy=child_policy)

        cursor.execute("SELECT id FROM folders WHERE parent_id = ?", (src_folder_id,))
        child_folders = [int(row['id']) for row in cursor.fetchall()]
        for child_folder_id in child_folders:
            self.move_folder(
                child_folder_id,
                dest_folder_id,
                conflict_policy=conflict_policy,
                file_conflict_policies=normalized_policies,
            )

        cursor.execute("SELECT COUNT(*) FROM file_folder_map WHERE folder_id = ?", (src_folder_id,))
        remaining_files = int(cursor.fetchone()[0])
        cursor.execute("SELECT COUNT(*) FROM folders WHERE parent_id = ?", (src_folder_id,))
        remaining_folders = int(cursor.fetchone()[0])
        self._execute_write(
            cursor, "UPDATE folders SET modif_date = ? WHERE id = ?", (time.time(), dest_folder_id), score=1
        )
        if remaining_files > 0 or remaining_folders > 0:
            # Preserve source folder only when explicit skip policies could explain remaining items.
            has_skip_policy = normalized_policies is not None and any(
                v == "skip" for v in normalized_policies.values()
            )
            if has_skip_policy:
                return
            raise errors.InvalidOperationError(
                f"Cannot remove source folder {src_folder_id} after merge: "
                f"{remaining_files} files and {remaining_folders} folders remain."
            )

        # Child moves already updated total_size across old_parent_id and dest_folder_id chains.
        self._execute_write(cursor, "DELETE FROM folders WHERE id = ?", (src_folder_id,), score=2)

    def move_folder(
        self,
        folder_id: int,
        new_parent_id: int,
        conflict_policy: str = "fail",
        file_conflict_policies: dict[int, str] | None = None,
    ) -> str:
        from .file_repository import VALID_CONFLICT_POLICIES

        policy = conflict_policy if conflict_policy in VALID_CONFLICT_POLICIES else "fail"
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT parent_id, name, total_size, COALESCE(folder_type, 'normal') as folder_type FROM folders WHERE id = ?", (folder_id,))
                info = cursor.fetchone()
                if not info: raise errors.PathNotFoundError(f"Folder {folder_id} not found")
                if (info['parent_id'] is None and info['name'] in ('TDrive', 'Recycle Bin')) or info['folder_type'] == FOLDER_TYPE_SHARED_ROOT:
                    raise errors.InvalidOperationError(
                        get_localized_text("errors.CANNOT_MODIFY_SYSTEM_FOLDER", "Cannot modify system root folder.")
                    )
                if self._is_item_in_trash(cursor, folder_id, 'folder'):
                    raise errors.InvalidOperationError(
                        get_localized_text("errors.CANNOT_MODIFY_TRASHED_ITEM", "Cannot modify items inside Recycle Bin.")
                    )
                old_parent_id = info['parent_id']
                if old_parent_id == new_parent_id:
                    return "moved"

                if new_parent_id is None or new_parent_id <= 0:
                    raise errors.InvalidOperationError("Destination folder ID must be positive.")
                cursor.execute("SELECT name FROM folders WHERE id = ?", (new_parent_id,))
                dest = cursor.fetchone()
                if not dest: raise errors.PathNotFoundError(f"Dest {new_parent_id} not found")
                if self._is_folder_in_trash(cursor, new_parent_id): raise errors.InvalidOperationError("Use delete to move to Recycle Bin")

                check_id: int | None = new_parent_id
                visited = set()
                while check_id is not None and check_id not in visited:
                    if check_id == folder_id: raise errors.InvalidOperationError("Cannot move folder into itself")
                    visited.add(check_id)
                    cursor.execute("SELECT parent_id FROM folders WHERE id = ?", (check_id,))
                    res = cursor.fetchone()
                    check_id = res['parent_id'] if res else None

                cursor.execute(
                    "SELECT id FROM folders WHERE parent_id = ? AND name = ? LIMIT 1",
                    (new_parent_id, info['name']),
                )
                existing = cursor.fetchone()
                target_name = info['name']
                outcome = "moved"

                if existing is not None:
                    dest_folder_id = int(existing['id'])
                    if policy == "skip":
                        return "skipped"
                    if policy == "rename":
                        target_name = self._resolve_unique_folder_name_with_cursor(cursor, new_parent_id, info['name'])
                        outcome = "renamed"
                    elif policy == "overwrite":
                        if dest_folder_id != int(folder_id):
                            self._merge_folder_into_existing(
                                cursor,
                                int(folder_id),
                                dest_folder_id,
                                old_parent_id,
                                "overwrite",
                                file_conflict_policies=file_conflict_policies,
                            )
                        return "merged"
                    else:
                        self._check_name_collision(cursor, new_parent_id, info['name'], 'folder')

                self._execute_write(
                    cursor,
                    "UPDATE folders SET parent_id = ?, name = ?, modif_date = ? WHERE id = ?",
                    (new_parent_id, target_name, time.time(), folder_id),
                    score=5,
                )
                self._update_folder_size_recursively(cursor, old_parent_id, -info['total_size'])
                self._update_folder_size_recursively(cursor, new_parent_id, info['total_size'])
                return outcome

    def get_folder_contents_recursive(self, folder_id: int) -> dict | None:
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()

            cursor.execute("SELECT name FROM folders WHERE id = ?", (folder_id,))
            root = cursor.fetchone()
            if not root:
                return None

            query = """
            WITH RECURSIVE
              folder_hierarchy(id, parent_id, name, path) AS (
                SELECT id, parent_id, name, name FROM folders WHERE id = :folder_id
                UNION ALL
                SELECT f.id, f.parent_id, f.name, fh.path || '/' || f.name FROM folders f JOIN folder_hierarchy fh ON f.parent_id = fh.id
              )
            SELECT
              fh.id, 'folder' as type, fh.name, SUBSTR(fh.path, LENGTH(:root_name) + 2) as relative_path,
              NULL as size, NULL as hash, NULL as file_id, NULL as forward_key
            FROM folder_hierarchy fh WHERE fh.id != :folder_id
            UNION ALL
            SELECT
              m.id, 'file' as type, m.name,
              CASE WHEN fh.id = :folder_id THEN m.name ELSE SUBSTR(fh.path, LENGTH(:root_name) + 2) || '/' || m.name END as relative_path,
              f.size, f.hash, f.id as file_id, f.forward_key
            FROM file_folder_map m
            JOIN files f ON m.file_id = f.id
            JOIN folder_hierarchy fh ON m.folder_id = fh.id;
            """
            cursor.execute(query, {"folder_id": folder_id, "root_name": root['name']})
            items = [dict(row) for row in cursor.fetchall()]
            return {"folder_name": root['name'], "items": items}

    def update_folder_thumbs_info(self, folder_id: int, msg_id: int, hash_val: str):
        with self.db.transaction() as conn:
            self._execute_write(conn.cursor(), "UPDATE folders SET thumbs_db_msg_id = ?, thumbs_db_hash = ? WHERE id = ?", 
                                (msg_id, hash_val, folder_id), score=1)

    def get_fragmented_folders(self, folder_ids: list[int]) -> list[int]:
        """
        Evaluates the given folders and returns a list of folder IDs that meet the fragmentation condition:
        1. Fragment sources > 3 OR
        2. Fragmented files >= 50% of total files
        """
        if not folder_ids:
            return []
            
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            rows = []
            for i in range(0, len(folder_ids), 900):
                batch = folder_ids[i:i + 900]
                placeholders = ','.join(['?'] * len(batch))
                query = f"""
                    SELECT m.folder_id, 
                           COUNT(f.id) as total_files,
                           COUNT(f.thumb_src_folder_id) as frag_count,
                           COUNT(DISTINCT f.thumb_src_folder_id) as source_count
                    FROM file_folder_map m
                    JOIN files f ON m.file_id = f.id
                    WHERE m.folder_id IN ({placeholders})
                    GROUP BY m.folder_id
                """
                cursor.execute(query, batch)
                rows.extend(cursor.fetchall())

        fragmented = []
        for row in rows:
            f_id = row['folder_id']
            total = row['total_files']
            frag_count = row['frag_count']
            source_count = row['source_count']
            
            if total == 0:
                continue
                
            if source_count > 3 or (frag_count / total) >= 0.5:
                fragmented.append(f_id)
                
        return fragmented

    def mark_files_thumb_src(self, file_ids: list, src_folder_id: Optional[int]):
        """Marks or clears the thumb_src_folder_id for moved files (chunked at 900)."""
        unique_ids = [int(fid) for fid in dict.fromkeys(file_ids or []) if fid is not None]
        if not unique_ids:
            return
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                for i in range(0, len(unique_ids), 900):
                    batch = unique_ids[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    query = f"UPDATE files SET thumb_src_folder_id = ? WHERE id IN ({placeholders})"
                    params = [src_folder_id] + batch
                    self._execute_write(cursor, query, tuple(params), score=1)

    def get_thumb_src_folders(self, file_ids: list) -> dict:
        """Returns a mapping of src_folder_id -> list of file_ids (chunked at 900)."""
        unique_ids = [int(fid) for fid in dict.fromkeys(file_ids or []) if fid is not None]
        if not unique_ids:
            return {}
        rows = []
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            for i in range(0, len(unique_ids), 900):
                batch = unique_ids[i:i + 900]
                placeholders = ",".join("?" for _ in batch)
                cursor.execute(
                    f"SELECT id, thumb_src_folder_id FROM files WHERE id IN ({placeholders}) AND thumb_src_folder_id IS NOT NULL",
                    batch,
                )
                rows.extend(cursor.fetchall())

        result: dict[int, list[int]] = {}
        for row in rows:
            src = row['thumb_src_folder_id']
            if src not in result:
                result[src] = []
            result[src].append(row['id'])
        return result

    def check_folder_exists(self, folder_id: int) -> bool:
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM folders WHERE id = ?", (folder_id,))
            return cursor.fetchone() is not None

    def check_folders_exist_batch(self, folder_ids: list[int]) -> set[int]:
        """Return the subset of folder_ids that currently exist in folders."""
        if not folder_ids:
            return set()
        existing: set[int] = set()
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            for i in range(0, len(folder_ids), 900):
                batch = folder_ids[i:i + 900]
                placeholders = ",".join("?" for _ in batch)
                cursor.execute(f"SELECT id FROM folders WHERE id IN ({placeholders})", batch)
                existing.update(row['id'] for row in cursor.fetchall())
        return existing

