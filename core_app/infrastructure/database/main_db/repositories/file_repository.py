import os
import sqlite3
import logging
import threading
import time
import uuid
from typing import Any, Callable, Mapping, Optional, Sequence
from core_app.core import errors
from core_app.core.settings_manager import get_localized_text
from .base_repository import BaseRepository


logger = logging.getLogger(__name__)

AUDIO_EXTENSIONS = ('.mp3', '.wav', '.flac', '.ogg', '.opus', '.m4a', '.wma', '.aac')
SUBTITLE_EXTENSIONS = ('.srt', '.ass', '.ssa', '.vtt', '.sub', '.smi')
VALID_CONFLICT_POLICIES = frozenset({"fail", "overwrite", "rename", "skip"})


class FileRepository(BaseRepository):
    def insert_file_content(
        self,
        file_hash: str,
        size: float,
        preview_msg_id: int | None = None,
        preview_hash: str | None = None,
        map_msg_id: int | None = None,
        has_thumb: bool = False,
        forward_key: str | None = None,
        preview_ver: int | None = None,
        format_ver: str | None = None,
        source_hash: str | None = None,
        map_sender_id: int | None = None,
    ) -> int:
        """Create a standalone content record in files table and return its file_id."""
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                self._execute_write(
                    cursor,
                    "INSERT INTO files (hash, size, preview_msg_id, preview_hash, map_msg_id, map_sender_id, has_thumb, forward_key, preview_ver, format_ver, source_hash) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (file_hash, size, preview_msg_id, preview_hash, map_msg_id, map_sender_id, 1 if has_thumb else 0, forward_key, preview_ver, format_ver, source_hash),
                    score=1,
                )
                return cursor.lastrowid

    def find_file_by_hash(self, file_hash: str) -> int | None:
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM files WHERE hash = ?", (file_hash,))
            row = cursor.fetchone()
            return row['id'] if row else None

    def find_file_by_source_hash(self, source_hash: str) -> int | None:
        """Return file_id whose recorded pre-faststart source_hash matches, or None."""
        if not source_hash:
            return None
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM files WHERE source_hash = ? LIMIT 1", (source_hash,))
            row = cursor.fetchone()
            return int(row['id']) if row else None

    def get_file_content_meta(self, file_id: int) -> dict | None:
        """Return canonical hash/size/source_hash metadata for a content row in files."""
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT id, hash, size, source_hash FROM files WHERE id = ? LIMIT 1", (file_id,))
            row = cursor.fetchone()
            if not row:
                return None
            return {
                "id": int(row["id"]),
                "hash": str(row["hash"] or ""),
                "size": int(row["size"] or 0),
                "source_hash": row["source_hash"],
            }

    def update_file_source_hash(self, file_id: int, source_hash: str | None) -> None:
        """Backfill files.source_hash only when currently NULL."""
        if not source_hash:
            return
        with self.db.transaction() as conn:
            self._execute_write(
                conn,
                "UPDATE files SET source_hash = ? WHERE id = ? AND source_hash IS NULL",
                (source_hash, file_id),
                score=1,
            )

    def find_files_by_hashes(self, file_hashes: list[str]) -> dict[str, int]:
        """Return {file_hash: file_id} for all matching hashes currently in the files table."""
        unique_hashes = [h for h in dict.fromkeys(file_hashes or []) if h]
        if not unique_hashes:
            return {}
        results: dict[str, int] = {}
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            for i in range(0, len(unique_hashes), 900):
                batch = unique_hashes[i:i + 900]
                placeholders = ",".join("?" for _ in batch)
                cursor.execute(
                    f"SELECT id, hash FROM files WHERE hash IN ({placeholders})",
                    batch,
                )
                for row in cursor.fetchall():
                    results[row["hash"]] = row["id"]
        return results

    def has_file_in_folder(self, folder_id: int, name: str, file_hash: str | None = None, require_map: bool = True) -> bool:
        """Return True if a matching active file entry exists in the target folder."""
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            query = """
                SELECT 1
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                WHERE m.folder_id = ? AND m.name = ?
            """
            params: list = [folder_id, name]
            if file_hash is not None:
                query += " AND f.hash = ?"
                params.append(file_hash)
            if require_map:
                query += " AND f.map_msg_id IS NOT NULL"
            query += " LIMIT 1"
            cursor.execute(query, params)
            return cursor.fetchone() is not None

    def find_file_by_name_in_folder(
        self, folder_id: int, name: str, exclude_id: int | None = None
    ) -> int | None:
        """Return the file_folder_map.id of a same-name file inside folder_id, or None."""
        with self._db_lock:
            cursor = self._get_conn().cursor()
            if exclude_id is not None:
                cursor.execute(
                    "SELECT id FROM file_folder_map WHERE folder_id = ? AND name = ? AND id != ? LIMIT 1",
                    (folder_id, name, exclude_id),
                )
            else:
                cursor.execute(
                    "SELECT id FROM file_folder_map WHERE folder_id = ? AND name = ? LIMIT 1",
                    (folder_id, name),
                )
            row = cursor.fetchone()
            return int(row["id"]) if row else None

    @staticmethod
    def _resolve_unique_file_name_with_cursor(cursor, folder_id: int, desired_name: str) -> str:
        """Pick a collision-free filename inside folder_id using 'stem (N).ext' numbering."""
        cursor.execute(
            "SELECT 1 FROM file_folder_map WHERE folder_id = ? AND name = ? LIMIT 1",
            (folder_id, desired_name),
        )
        if cursor.fetchone() is None:
            return desired_name
        base_name, ext = os.path.splitext(desired_name)
        counter = 1
        while True:
            candidate = f"{base_name} ({counter}){ext}"
            cursor.execute(
                "SELECT 1 FROM file_folder_map WHERE folder_id = ? AND name = ? LIMIT 1",
                (folder_id, candidate),
            )
            if cursor.fetchone() is None:
                return candidate
            counter += 1

    def ensure_unique_file_name(self, folder_id: int, desired_name: str) -> str:
        """Return a collision-free file name inside folder_id by appending ' (N)' before extension."""
        with self._db_lock:
            cursor = self._get_conn().cursor()
            return self._resolve_unique_file_name_with_cursor(cursor, folder_id, desired_name)

    def add_file(self, folder_id: int, name: str, modif_date_ts: float,
                 file_id: int | None = None, file_hash: str | None = None, size: float | None = None,
                 preview_msg_id: int | None = None, preview_hash: str | None = None,
                 map_msg_id: int | None = None, has_thumb: bool = False,
                 forward_key: str | None = None, conflict_policy: str = "fail",
                 preview_ver: int | None = None,
                 thumb_pack_msg_id: int | None = None,
                 thumb_offset: int | None = None,
                 thumb_length: int | None = None,
                 format_ver: str | None = None,
                 source_hash: str | None = None,
                 map_sender_id: int | None = None):
        if not self._is_valid_item_name(name):
            raise errors.InvalidNameError(
                get_localized_text("errors.INVALID_FILE_NAME", "File name '{name}' contains invalid characters.").format(name=name)
            )
        policy = conflict_policy if conflict_policy in VALID_CONFLICT_POLICIES else "fail"

        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                if self._is_folder_in_trash(cursor, folder_id):
                    raise errors.InvalidOperationError(
                        get_localized_text("errors.CANNOT_ADD_FILE_IN_TRASH", "Cannot add files inside the Recycle Bin.")
                    )

                if policy == "rename":
                    name = self._resolve_unique_file_name_with_cursor(cursor, folder_id, name)
                elif policy == "overwrite":
                    cursor.execute(
                        "SELECT id FROM file_folder_map WHERE folder_id = ? AND name = ? LIMIT 1",
                        (folder_id, name),
                    )
                    existing = cursor.fetchone()
                    if existing is not None:
                        from .trash_repository import TrashRepository

                        TrashRepository(self.db).soft_delete_item(int(existing['id']), 'file')
                else:
                    # Both "fail" and "skip" reject collisions here so add_file always returns (file_id, ui_id).
                    self._check_name_collision(cursor, folder_id, name, 'file')
                
                target_file_id = file_id
                target_size = size

                if target_file_id is None:
                    if file_hash is None or size is None:
                        raise ValueError("file_hash and size are required when creating new file content.")
                    
                    self._execute_write(cursor,
                        "INSERT INTO files (hash, size, preview_msg_id, preview_hash, map_msg_id, map_sender_id, has_thumb, forward_key, preview_ver, "
                        "thumb_pack_msg_id, thumb_offset, thumb_length, format_ver, source_hash) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (file_hash, size, preview_msg_id, preview_hash, map_msg_id, map_sender_id, 1 if has_thumb else 0, forward_key, preview_ver,
                         thumb_pack_msg_id, thumb_offset, thumb_length, format_ver, source_hash), score=1
                    )
                    target_file_id = cursor.lastrowid
                else:
                    cursor.execute(
                        "SELECT size, COALESCE(has_thumb, 0) AS has_thumb, thumb_src_folder_id, thumb_pack_msg_id FROM files WHERE id = ?",
                        (target_file_id,),
                    )
                    row = cursor.fetchone()
                    target_size = row['size']
                    # Preserve cross-device thumbnail lookup when linking an existing legacy file into a new folder.
                    if (
                        row['has_thumb'] == 1
                        and row['thumb_src_folder_id'] is None
                        and row['thumb_pack_msg_id'] is None
                    ):
                        cursor.execute(
                            """
                            SELECT m.folder_id
                            FROM file_folder_map m
                            JOIN folders fd ON m.folder_id = fd.id
                            WHERE m.file_id = ? AND m.folder_id != ?
                            ORDER BY CASE WHEN fd.thumbs_db_msg_id IS NOT NULL AND fd.thumbs_db_msg_id != 0 THEN 0 ELSE 1 END,
                                     m.id ASC
                            LIMIT 1
                            """,
                            (target_file_id, folder_id),
                        )
                        src_row = cursor.fetchone()
                        if src_row is not None:
                            self._execute_write(
                                cursor,
                                "UPDATE files SET thumb_src_folder_id = ? WHERE id = ?",
                                (int(src_row['folder_id']), target_file_id),
                                score=1,
                            )

                self._execute_write(cursor,
                    "INSERT INTO file_folder_map (folder_id, file_id, name, modif_date) VALUES (?, ?, ?, ?)",
                    (folder_id, target_file_id, name, modif_date_ts), score=1
                )
                
                ui_file_id = cursor.lastrowid

                self._update_folder_size_recursively(cursor, folder_id, float(target_size or 0.0))
                
                return target_file_id, ui_file_id

    def count_files_by_forward_key(self, forward_key: str) -> int:
        """Return number of files rows still referencing an immutable forward_key."""
        if not forward_key:
            return 0
        with self._db_lock:
            cursor = self._get_conn().cursor()
            cursor.execute("SELECT COUNT(*) FROM files WHERE forward_key = ?", (str(forward_key),))
            row = cursor.fetchone()
            return int(row[0]) if row else 0

    def find_file_by_forward_key(self, forward_key: str) -> int | None:
        """Return the first files.id referencing forward_key, or None."""
        if not forward_key:
            return None
        with self._db_lock:
            cursor = self._get_conn().cursor()
            cursor.execute("SELECT id FROM files WHERE forward_key = ? LIMIT 1", (str(forward_key),))
            row = cursor.fetchone()
            return int(row["id"]) if row else None

    def get_file_details(self, map_id: int) -> dict | None:
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("""
                SELECT m.id as map_id, m.name, f.id as file_id, f.size, f.hash, f.source_hash as source_hash,
                       f.preview_msg_id, f.preview_hash, f.map_msg_id as map_msg_id,
                       f.forward_key as forward_key, f.format_ver as format_ver
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                WHERE m.id = ?
            """, (map_id,))
            row = cursor.fetchone()
            if not row:
                return None

            return {
                "id": row['map_id'],
                "file_id": row['file_id'],
                "name": row['name'],
                "size": row['size'],
                "hash": row['hash'],
                "source_hash": row['source_hash'],
                "preview_msg_id": row['preview_msg_id'],
                "preview_hash": row['preview_hash'],
                "map_msg_id": row['map_msg_id'],
                "forward_key": row['forward_key'],
                "format_ver": row['format_ver'],
            }

    def update_file_map_msg_id(
        self, file_id: int, msg_id: int | None, map_sender_id: int | None = None
    ):
        """Update files.map_msg_id and replace map_sender_id so stale sender hints never linger."""
        with self.db.transaction() as conn:
            self._execute_write(
                conn,
                "UPDATE files SET map_msg_id = ?, map_sender_id = ? WHERE id = ?",
                (msg_id, map_sender_id, file_id),
                score=1,
            )

    def update_file_map_sender_id(self, file_id: int, map_sender_id: int | None) -> None:
        """Backfill files.map_sender_id without modifying map_msg_id."""
        with self.db.transaction() as conn:
            self._execute_write(
                conn,
                "UPDATE files SET map_sender_id = ? WHERE id = ?",
                (map_sender_id, file_id),
                score=1,
            )

    def get_file_map_info(self, file_id: int) -> tuple[int | None, int | None]:
        """Return (map_msg_id, map_sender_id) for the given file_id."""
        with self._db_lock:
            cursor = self._get_conn().cursor()
            cursor.execute("SELECT map_msg_id, map_sender_id FROM files WHERE id = ?", (file_id,))
            row = cursor.fetchone()
            if not row:
                return None, None
            return row["map_msg_id"], row["map_sender_id"]

    def update_file_format_ver(self, file_id: int, format_ver: str | None) -> None:
        """Persist format_ver for a single file record."""
        with self.db.transaction() as conn:
            self._execute_write(
                conn,
                "UPDATE files SET format_ver = ? WHERE id = ?",
                (format_ver, file_id),
                score=1,
            )

    def update_file_format_vers_batch(self, updates: list[tuple[int, str | None]]) -> None:
        """Persist format_ver values for multiple file records inside one batch transaction."""
        if not updates:
            return
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                for file_id, format_ver in updates:
                    self._execute_write(
                        cursor,
                        "UPDATE files SET format_ver = ? WHERE id = ?",
                        (format_ver, file_id),
                        score=1,
                    )

    def update_file_map_and_format_ver(
        self,
        file_id: int,
        map_msg_id: int | None,
        format_ver: str | None,
        map_sender_id: int | None = None,
    ) -> None:
        """Atomically persist map_msg_id, map_sender_id, and format_ver for a single file record."""
        with self.db.transaction() as conn:
            self._execute_write(
                conn,
                "UPDATE files SET map_msg_id = ?, map_sender_id = ?, format_ver = ? WHERE id = ?",
                (map_msg_id, map_sender_id, format_ver, file_id),
                score=1,
            )

    def update_file_map_msg_ids_batch(
        self, updates: list[tuple[int, int]] | list[tuple[int, int, int | None]]
    ) -> None:
        """Persist map_msg_id (and optional map_sender_id) values inside one batch transaction."""
        if not updates:
            return
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                for entry in updates:
                    if len(entry) >= 3:
                        file_id, msg_id, map_sender_id = entry[0], entry[1], entry[2]
                    else:
                        file_id, msg_id = entry[0], entry[1]
                        map_sender_id = None
                    self._execute_write(
                        cursor,
                        "UPDATE files SET map_msg_id = ?, map_sender_id = ? WHERE id = ?",
                        (msg_id, map_sender_id, file_id),
                        score=1,
                    )

    def rename_file(self, map_id: int, new_name: str):
        if not self._is_valid_item_name(new_name): raise errors.InvalidNameError(f"Invalid name '{new_name}'")
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                cursor.execute("SELECT folder_id FROM file_folder_map WHERE id = ?", (map_id,))
                info = cursor.fetchone()
                if not info: raise errors.PathNotFoundError(f"File {map_id} not found")
                if self._is_item_in_trash(cursor, map_id, 'file', folder_id=info['folder_id']):
                    raise errors.InvalidOperationError(
                        get_localized_text("errors.CANNOT_MODIFY_TRASHED_ITEM", "Cannot modify items inside Recycle Bin.")
                    )
                self._check_name_collision(cursor, info['folder_id'], new_name, 'file', exclude_id=map_id)
                self._execute_write(cursor, "UPDATE file_folder_map SET name = ?, modif_date = ? WHERE id = ?", (new_name, time.time(), map_id), score=1)

    def _is_folder_in_shared_zone(self, cursor: sqlite3.Cursor, folder_id: int | None) -> bool:
        """Return True if folder_id is inside the read-only Shared Zone subtree."""
        from core_app.infrastructure.database.main_db.database import FOLDER_TYPE_SHARED_ROOT

        current_id = folder_id
        visited: set[int] = set()
        while current_id is not None and current_id not in visited:
            visited.add(int(current_id))
            cursor.execute("SELECT parent_id, folder_type FROM folders WHERE id = ?", (current_id,))
            row = cursor.fetchone()
            if not row:
                return False
            if row["folder_type"] == FOLDER_TYPE_SHARED_ROOT:
                return True
            current_id = row["parent_id"]
        return False

    def batch_rename_files(self, renames: list[tuple[int, str]]) -> list[dict]:
        """Atomically rename multiple files using a two-phase temp-name step for swaps/shifts."""
        if not renames:
            raise errors.InvalidOperationError("Batch rename list cannot be empty.")

        seen_ids: set[int] = set()
        validated_pairs: list[tuple[int, str]] = []
        for map_id, new_name in renames:
            map_id_int = int(map_id)
            if map_id_int in seen_ids:
                raise errors.InvalidOperationError(f"Duplicate file id {map_id_int} in batch rename.")
            seen_ids.add(map_id_int)
            if (
                not isinstance(new_name, str)
                or not self._is_valid_item_name(new_name)
                or new_name.endswith((".", " "))
                or len(new_name) > 255
            ):
                raise errors.InvalidNameError(f"Invalid name '{new_name}'")
            validated_pairs.append((map_id_int, new_name))

        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                changing_by_folder: dict[int, list[tuple[int, str, str]]] = {}
                shared_zone_cache: dict[int, bool] = {}

                for map_id_int, new_name in validated_pairs:
                    cursor.execute(
                        "SELECT id, folder_id, name FROM file_folder_map WHERE id = ?",
                        (map_id_int,),
                    )
                    row = cursor.fetchone()
                    if not row:
                        raise errors.PathNotFoundError(f"File {map_id_int} not found")
                    folder_id = int(row["folder_id"])
                    old_name = str(row["name"])
                    if self._is_item_in_trash(cursor, map_id_int, 'file', folder_id=folder_id):
                        raise errors.InvalidOperationError(
                            get_localized_text("errors.CANNOT_MODIFY_TRASHED_ITEM", "Cannot modify items inside Recycle Bin.")
                        )
                    if folder_id not in shared_zone_cache:
                        shared_zone_cache[folder_id] = self._is_folder_in_shared_zone(cursor, folder_id)
                    if shared_zone_cache[folder_id]:
                        raise errors.InvalidOperationError(
                            get_localized_text("errors.SHARED_ZONE_READ_ONLY", "Cannot modify files inside Shared Zone.")
                        )
                    if old_name != new_name:
                        changing_by_folder.setdefault(folder_id, []).append((map_id_int, old_name, new_name))

                if not changing_by_folder:
                    return []

                now_ts = time.time()
                results: list[dict] = []

                for folder_id, entries in changing_by_folder.items():
                    target_names: set[str] = set()
                    old_names = {old_name for _, old_name, _ in entries}
                    batch_ids = [mid for mid, _, _ in entries]
                    for _, _, new_name in entries:
                        if new_name in target_names:
                            raise errors.ItemAlreadyExistsError(
                                get_localized_text(
                                    "errors.FILE_ALREADY_EXISTS_NAMED",
                                    "A file named '{name}' already exists in this location.",
                                ).format(name=new_name)
                            )
                        target_names.add(new_name)

                    name_placeholders = ",".join("?" for _ in target_names)
                    id_placeholders = ",".join("?" for _ in batch_ids)
                    cursor.execute(
                        f"SELECT name FROM file_folder_map "
                        f"WHERE folder_id = ? AND name IN ({name_placeholders}) AND id NOT IN ({id_placeholders}) "
                        f"LIMIT 1",
                        [folder_id, *target_names, *batch_ids],
                    )
                    collision = cursor.fetchone()
                    if collision is not None:
                        raise errors.ItemAlreadyExistsError(
                            get_localized_text(
                                "errors.FILE_ALREADY_EXISTS_NAMED",
                                "A file named '{name}' already exists in this location.",
                            ).format(name=collision["name"])
                        )

                    needs_temp_phase = bool(target_names & old_names)
                    if needs_temp_phase:
                        for map_id_int, _, _ in entries:
                            temp_name = f"__tdrive_batch_tmp_{uuid.uuid4().hex}_{map_id_int}"
                            self._execute_write(
                                cursor,
                                "UPDATE file_folder_map SET name = ? WHERE id = ?",
                                (temp_name, map_id_int),
                                score=0,
                            )

                    for map_id_int, old_name, new_name in entries:
                        self._execute_write(
                            cursor,
                            "UPDATE file_folder_map SET name = ?, modif_date = ? WHERE id = ?",
                            (new_name, now_ts, map_id_int),
                            score=1,
                        )
                        results.append({
                            "id": map_id_int,
                            "old_name": old_name,
                            "new_name": new_name,
                            "folder_id": folder_id,
                        })

                return results

    def move_file(self, map_id: int, new_parent_id: int, conflict_policy: str = "fail") -> str:
        policy = conflict_policy if conflict_policy in VALID_CONFLICT_POLICIES else "fail"
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                cursor.execute("""
                    SELECT m.folder_id, m.name, m.file_id, f.size
                    FROM file_folder_map m JOIN files f ON m.file_id = f.id WHERE m.id = ?
                """, (map_id,))
                info = cursor.fetchone()
                if not info: raise errors.PathNotFoundError(f"File {map_id} not found")
                old_parent_id = info['folder_id']
                if self._is_item_in_trash(cursor, map_id, 'file', folder_id=old_parent_id):
                    raise errors.InvalidOperationError(
                        get_localized_text("errors.CANNOT_MODIFY_TRASHED_ITEM", "Cannot modify items inside Recycle Bin.")
                    )
                if old_parent_id == new_parent_id:
                    return "moved"

                if new_parent_id is None or new_parent_id <= 0:
                    raise errors.InvalidOperationError("Destination folder ID must be positive.")
                cursor.execute("SELECT name FROM folders WHERE id = ?", (new_parent_id,))
                dest = cursor.fetchone()
                if not dest: raise errors.PathNotFoundError(f"Dest folder {new_parent_id} not found")
                if self._is_folder_in_trash(cursor, new_parent_id): raise errors.InvalidOperationError("Use delete to move to Recycle Bin")

                cursor.execute(
                    "SELECT id FROM file_folder_map WHERE folder_id = ? AND name = ? LIMIT 1",
                    (new_parent_id, info['name']),
                )
                existing = cursor.fetchone()
                target_name = info['name']
                outcome = "moved"

                if existing is not None:
                    if policy == "skip":
                        return "skipped"
                    if policy == "rename":
                        target_name = self._resolve_unique_file_name_with_cursor(cursor, new_parent_id, info['name'])
                        outcome = "renamed"
                    elif policy == "overwrite":
                        if int(existing['id']) != int(map_id):
                            from .trash_repository import TrashRepository

                            TrashRepository(self.db).soft_delete_item(int(existing['id']), 'file')
                        outcome = "overwritten"
                    else:
                        self._check_name_collision(cursor, new_parent_id, info['name'], 'file')

                self._execute_write(
                    cursor,
                    "UPDATE file_folder_map SET folder_id = ?, name = ?, modif_date = ? WHERE id = ?",
                    (new_parent_id, target_name, time.time(), map_id),
                    score=5,
                )

                # Mark source folder so legacy folder thumbnails don't break during move gap.
                # Pack-backed files are location-independent and never set thumb_src_folder_id.
                cursor.execute(
                    "SELECT thumb_src_folder_id, thumb_pack_msg_id FROM files WHERE id = ?",
                    (info['file_id'],),
                )
                src_row = cursor.fetchone()
                if src_row['thumb_src_folder_id'] is None and src_row['thumb_pack_msg_id'] is None:
                    self._execute_write(cursor, "UPDATE files SET thumb_src_folder_id = ? WHERE id = ?", (old_parent_id, info['file_id']), score=1)

                self._update_folder_size_recursively(cursor, old_parent_id, -info['size'])
                self._update_folder_size_recursively(cursor, new_parent_id, info['size'])
                return outcome

    def update_file_preview_info(self, file_id: int, msg_id: int, hash_val: str):
        with self.db.transaction() as conn:
            self._execute_write(conn, "UPDATE files SET preview_msg_id = ?, preview_hash = ? WHERE id = ?", (msg_id, hash_val, file_id), score=1)

    def register_thumb_pack(
        self,
        msg_id: int,
        pack_hash: str,
        total_entries: int,
        total_bytes: int,
        file_spans: Mapping[int, tuple[int, int]],
    ) -> list[int]:
        """Register an immutable thumbnail pack and point files at their entry spans.

        Returns previously referenced pack message IDs that may now have dead space.
        """
        old_pack_ids: list[int] = []
        seen_old: set[int] = set()
        normalized_spans = {
            int(fid): (int(offset), int(length))
            for fid, (offset, length) in (file_spans or {}).items()
        }
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                self._execute_write(
                    cursor,
                    "INSERT OR REPLACE INTO thumb_packs "
                    "(msg_id, pack_hash, total_entries, total_bytes, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (int(msg_id), str(pack_hash), int(total_entries), int(total_bytes), time.time()),
                    score=1,
                )
                fid_list = list(normalized_spans.keys())
                for i in range(0, len(fid_list), 900):
                    batch = fid_list[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    cursor.execute(
                        f"SELECT id, thumb_pack_msg_id FROM files WHERE id IN ({placeholders})",
                        batch,
                    )
                    for row in cursor.fetchall():
                        prev_pack = row["thumb_pack_msg_id"]
                        if prev_pack is not None and int(prev_pack) != int(msg_id):
                            prev_int = int(prev_pack)
                            if prev_int not in seen_old:
                                seen_old.add(prev_int)
                                old_pack_ids.append(prev_int)
                for fid, (offset, length) in normalized_spans.items():
                    self._execute_write(
                        cursor,
                        "UPDATE files SET thumb_pack_msg_id = ?, thumb_offset = ?, thumb_length = ?, "
                        "has_thumb = 1, thumb_src_folder_id = NULL WHERE id = ?",
                        (int(msg_id), offset, length, fid),
                        score=1,
                    )
        return old_pack_ids

    def get_thumb_pack_info(self, pack_msg_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
        """Return thumb_packs metadata keyed by msg_id for the requested pack IDs."""
        ids = [int(mid) for mid in (pack_msg_ids or [])]
        if not ids:
            return {}
        result: dict[int, dict[str, Any]] = {}
        with self._db_lock:
            cursor = self._get_conn().cursor()
            for i in range(0, len(ids), 900):
                batch = ids[i:i + 900]
                placeholders = ",".join("?" for _ in batch)
                cursor.execute(
                    f"SELECT msg_id, pack_hash, total_entries, total_bytes, created_at "
                    f"FROM thumb_packs WHERE msg_id IN ({placeholders})",
                    batch,
                )
                for row in cursor.fetchall():
                    result[int(row["msg_id"])] = {
                        "msg_id": int(row["msg_id"]),
                        "pack_hash": row["pack_hash"],
                        "total_entries": int(row["total_entries"]),
                        "total_bytes": int(row["total_bytes"]),
                        "created_at": float(row["created_at"]),
                    }
        return result

    def compute_pack_liveness(
        self, pack_msg_ids: Optional[Sequence[int]] = None
    ) -> list[dict[str, Any]]:
        """Compute live/dead byte ratios for packs (all packs when pack_msg_ids is None)."""
        batches: list[Optional[list[int]]]
        if pack_msg_ids is not None:
            ids = [int(mid) for mid in pack_msg_ids]
            if not ids:
                return []
            batches = [ids[i:i + 900] for i in range(0, len(ids), 900)]
        else:
            batches = [None]
        results: list[dict[str, Any]] = []
        with self._db_lock:
            cursor = self._get_conn().cursor()
            for batch in batches:
                if batch is None:
                    cursor.execute(
                        "SELECT p.msg_id, p.pack_hash, p.total_entries, p.total_bytes, "
                        "COUNT(f.id) AS live_entries, "
                        "COALESCE(SUM(COALESCE(f.thumb_length, 0)), 0) AS live_bytes "
                        "FROM thumb_packs p LEFT JOIN files f ON f.thumb_pack_msg_id = p.msg_id "
                        "GROUP BY p.msg_id, p.pack_hash, p.total_entries, p.total_bytes "
                        "ORDER BY p.msg_id ASC"
                    )
                else:
                    placeholders = ",".join("?" for _ in batch)
                    cursor.execute(
                        f"SELECT p.msg_id, p.pack_hash, p.total_entries, p.total_bytes, "
                        f"COUNT(f.id) AS live_entries, "
                        f"COALESCE(SUM(COALESCE(f.thumb_length, 0)), 0) AS live_bytes "
                        f"FROM thumb_packs p LEFT JOIN files f ON f.thumb_pack_msg_id = p.msg_id "
                        f"WHERE p.msg_id IN ({placeholders}) "
                        f"GROUP BY p.msg_id, p.pack_hash, p.total_entries, p.total_bytes "
                        f"ORDER BY p.msg_id ASC",
                        batch,
                    )
                for row in cursor.fetchall():
                    total_bytes = int(row["total_bytes"] or 0)
                    live_entries = int(row["live_entries"] or 0)
                    live_bytes = int(row["live_bytes"] or 0)
                    if live_entries == 0 or total_bytes <= 0:
                        dead_ratio = 1.0
                    else:
                        dead_ratio = 1.0 - (live_bytes / total_bytes)
                    results.append({
                        "msg_id": int(row["msg_id"]),
                        "pack_hash": row["pack_hash"],
                        "total_entries": int(row["total_entries"]),
                        "total_bytes": total_bytes,
                        "live_entries": live_entries,
                        "live_bytes": live_bytes,
                        "dead_ratio": dead_ratio,
                    })
        results.sort(key=lambda item: item["msg_id"])
        return results

    def delete_thumb_packs(self, pack_msg_ids: Sequence[int]) -> int:
        """Delete thumb_packs rows that are no longer referenced by any file."""
        ids = [int(mid) for mid in (pack_msg_ids or [])]
        if not ids:
            return 0
        deleted = 0
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                for i in range(0, len(ids), 900):
                    batch = ids[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    self._execute_write(
                        cursor,
                        f"DELETE FROM thumb_packs WHERE msg_id IN ({placeholders}) "
                        "AND NOT EXISTS (SELECT 1 FROM files WHERE files.thumb_pack_msg_id = thumb_packs.msg_id)",
                        batch,
                        score=1,
                    )
                    deleted += int(cursor.rowcount or 0)
        return deleted

    def clear_legacy_folder_thumbs_if_migrated(self, folder_ids: Sequence[int]) -> list[int]:
        """Clear legacy folder thumbs metadata once no file relies on the folder package."""
        ids = [int(fid) for fid in (folder_ids or [])]
        if not ids:
            return []
        cleared_msg_ids: list[int] = []
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                for i in range(0, len(ids), 900):
                    batch = ids[i:i + 900]
                    placeholders = ",".join("?" for _ in batch)
                    cursor.execute(
                        f"SELECT id, thumbs_db_msg_id FROM folders "
                        f"WHERE id IN ({placeholders}) AND thumbs_db_msg_id IS NOT NULL",
                        batch,
                    )
                    folder_rows = cursor.fetchall()
                    for folder_row in folder_rows:
                        folder_id = int(folder_row["id"])
                        legacy_msg_id = folder_row["thumbs_db_msg_id"]
                        cursor.execute(
                            """
                            SELECT 1 FROM files f
                            WHERE COALESCE(f.has_thumb, 0) = 1
                              AND f.thumb_pack_msg_id IS NULL
                              AND (
                                  f.thumb_src_folder_id = ?
                                  OR EXISTS (
                                      SELECT 1 FROM file_folder_map m
                                      WHERE m.file_id = f.id AND m.folder_id = ?
                                  )
                              )
                            LIMIT 1
                            """,
                            (folder_id, folder_id),
                        )
                        if cursor.fetchone() is not None:
                            continue
                        self._execute_write(
                            cursor,
                            "UPDATE folders SET thumbs_db_msg_id = NULL, thumbs_db_hash = NULL WHERE id = ?",
                            (folder_id,),
                            score=1,
                        )
                        if legacy_msg_id is not None:
                            cleared_msg_ids.append(int(legacy_msg_id))
        return cleared_msg_ids

    def search_db_items(
        self,
        search_term: str,
        base_folder_id: int,
        progress_callback: Callable,
        cancel_event: Optional[threading.Event] = None,
    ):
        if cancel_event and cancel_event.is_set():
            return
        clean_term = search_term.replace('"', '""')
        fts_query = f'"{clean_term}" *'
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT parent_id, name FROM folders WHERE id = ?", (base_folder_id,))
            root_check = cursor.fetchone()
            is_global_search = bool(root_check and root_check['parent_id'] is None and root_check['name'] == 'TDrive')

        # Batching variables
        folders_batch: list[dict] = []
        files_batch: list[dict] = []
        
        def yield_batch():
            nonlocal folders_batch, files_batch
            if folders_batch or files_batch:
                progress_callback({"folders": folders_batch, "files": files_batch})
                folders_batch, files_batch = [], []

        # Query structure with optional ancestry check and single FTS5 MATCH CTE
        if not is_global_search:
            cte_prefix = """
            WITH RECURSIVE
            ancestors(id) AS (
                SELECT id FROM folders WHERE id = ?
                UNION ALL
                SELECT f.id FROM folders f JOIN ancestors a ON f.parent_id = a.id
            ),
            matched AS (
                SELECT item_type, item_id FROM search_index WHERE search_index MATCH ?
            )
            """
            ancestry_filter_folder = "AND f.parent_id IN (SELECT id FROM ancestors)"
            ancestry_filter_file = "AND m.folder_id IN (SELECT id FROM ancestors)"
            sql_params = [base_folder_id, fts_query]
        else:
            cte_prefix = """
            WITH RECURSIVE
            trashed_folders(id) AS (
                SELECT id FROM folders WHERE parent_id IS NULL AND name = 'Recycle Bin'
                UNION ALL
                SELECT f.id FROM folders f JOIN trashed_folders tf ON f.parent_id = tf.id
            ),
            matched AS (
                SELECT item_type, item_id FROM search_index WHERE search_index MATCH ?
            )
            """
            ancestry_filter_folder = (
                "AND f.parent_id IS NOT NULL "
                "AND f.id NOT IN (SELECT id FROM trashed_folders) "
                "AND f.parent_id NOT IN (SELECT id FROM trashed_folders) "
                "AND NOT EXISTS (SELECT 1 FROM trash_metadata tm WHERE tm.item_type = 'folder' AND tm.item_id = f.id)"
            )
            ancestry_filter_file = (
                "AND m.folder_id NOT IN (SELECT id FROM trashed_folders) "
                "AND NOT EXISTS (SELECT 1 FROM trash_metadata tm WHERE tm.item_type = 'file' AND tm.item_id = m.id)"
            )
            sql_params = [fts_query]

        full_sql = f"""
        {cte_prefix}
        SELECT 
            'folder' as type, f.id, f.parent_id, f.name, f.total_size as size, f.modif_date,
            COALESCE(f.folder_type, 'normal') as folder_type, f.icon_data as icon_data,
            NULL as forward_key, NULL as preview_msg_id
        FROM matched s
        JOIN folders f ON s.item_id = f.id
        WHERE s.item_type = 'folder' AND COALESCE(f.folder_type, 'normal') != 'shared_root' {ancestry_filter_folder}
        
        UNION ALL
        
        SELECT 
            'file' as type, m.id, m.folder_id as parent_id, m.name, fl.size, m.modif_date,
            NULL as folder_type, NULL as icon_data,
            fl.forward_key as forward_key, fl.preview_msg_id as preview_msg_id
        FROM matched s
        JOIN file_folder_map m ON s.item_id = m.id
        JOIN files fl ON m.file_id = fl.id
        WHERE s.item_type = 'file' {ancestry_filter_file}
        """

        try:
            with self._db_lock:
                cursor.execute(full_sql, sql_params)
                rows = cursor.fetchall()
            am_pm = self._get_time_period_labels()
            count = 0
            for row in rows:
                if cancel_event and cancel_event.is_set():
                    return
                if row['type'] == 'folder':
                    folders_batch.append({
                        "id": row['id'], "parent_id": row['parent_id'], "name": row['name'],
                        "raw_size": row['size'], "size": self._format_size(row['size']),
                        "modif_date_ts": float(row['modif_date'] or 0),
                        "modif_date": self._format_timestamp(row['modif_date'], am_pm=am_pm),
                        "folder_type": row['folder_type'], "icon_data": row['icon_data'],
                    })
                else:
                    files_batch.append({
                        "id": row['id'], "parent_id": row['parent_id'], "name": row['name'],
                        "raw_size": row['size'], "size": self._format_size(row['size']),
                        "modif_date_ts": float(row['modif_date'] or 0),
                        "modif_date": self._format_timestamp(row['modif_date'], am_pm=am_pm),
                        "forward_key": row['forward_key'],
                        "preview_msg_id": row['preview_msg_id'],
                    })
                
                count += 1
                if count >= 50:
                    yield_batch()
                    count = 0
            
            yield_batch()
            
        except sqlite3.OperationalError as e:
            logger.error(f"FTS5 Search failed: {e}")
            raise

    def _format_audio_row(self, row: sqlite3.Row, am_pm: tuple[str, str] | None = None) -> dict:
        """Convert a database audio file row into a frontend-ready dictionary."""
        return {
            "id": row["map_id"],
            "file_id": row["file_id"],
            "file_hash": row["file_hash"],
            "name": row["name"],
            "parent_id": row["folder_id"],
            "folder_id": row["folder_id"],
            "folder_name": row["folder_name"],
            "folder_path": row["folder_path"],
            "raw_size": row["size"],
            "size": self._format_size(row["size"]),
            "raw_date": row["modif_date"] or 0,
            "modif_date": self._format_timestamp(row["modif_date"], am_pm=am_pm),
        }

    def get_active_stream_file_info(self, map_id: int) -> dict | None:
        """Return stream metadata for map_id only if it exists and is outside Trash/Recycle Bin."""
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            sql = """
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
            SELECT
                m.name AS name,
                f.id AS content_id,
                f.size AS size,
                f.hash AS hash,
                f.forward_key AS forward_key
            FROM file_folder_map m
            JOIN files f ON m.file_id = f.id
            WHERE m.id = ?
              AND NOT EXISTS (
                  SELECT 1 FROM trash_metadata tm
                  WHERE tm.item_id = m.id AND tm.item_type = 'file'
              )
              AND NOT EXISTS (
                  SELECT 1 FROM ancestors a
                  WHERE (a.parent_id IS NULL AND a.name = 'Recycle Bin')
                     OR EXISTS (
                         SELECT 1 FROM trash_metadata tm
                         WHERE tm.item_id = a.id AND tm.item_type = 'folder'
                     )
              )
            """
            cursor.execute(sql, (map_id, map_id))
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_all_audio_files(self) -> list[dict]:
        """Return all non-trashed audio files under TDrive with resolved folder paths."""
        ext_clauses = " OR ".join("LOWER(m.name) LIKE ?" for _ in AUDIO_EXTENSIONS)
        ext_params = [f"%.{ext.lstrip('.')}" for ext in AUDIO_EXTENSIONS]
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            sql = f"""
            WITH RECURSIVE folder_tree(id, name, path) AS (
                SELECT id, name, name
                FROM folders
                WHERE parent_id IS NULL AND name = 'TDrive'
                UNION ALL
                SELECT f.id, f.name, ft.path || ' / ' || f.name
                FROM folders f
                JOIN folder_tree ft ON f.parent_id = ft.id
                WHERE f.name != 'Recycle Bin'
                  AND NOT EXISTS (
                      SELECT 1 FROM trash_metadata tm
                      WHERE tm.item_id = f.id AND tm.item_type = 'folder'
                  )
            )
            SELECT
                m.id AS map_id,
                m.file_id AS file_id,
                fl.hash AS file_hash,
                m.name AS name,
                m.folder_id AS folder_id,
                ft.name AS folder_name,
                ft.path AS folder_path,
                fl.size AS size,
                m.modif_date AS modif_date
            FROM file_folder_map m
            JOIN files fl ON m.file_id = fl.id
            JOIN folder_tree ft ON m.folder_id = ft.id
            WHERE ({ext_clauses})
              AND NOT EXISTS (
                  SELECT 1 FROM trash_metadata tm
                  WHERE tm.item_id = m.id AND tm.item_type = 'file'
              )
            ORDER BY m.name COLLATE NOCASE ASC
            """
            cursor.execute(sql, ext_params)
            rows = cursor.fetchall()
        am_pm = self._get_time_period_labels()
        return [self._format_audio_row(row, am_pm=am_pm) for row in rows]

    def get_file_folder_id(self, map_id: int) -> int | None:
        """Return the owning folder_id for a file_folder_map row, or None if missing."""
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT folder_id FROM file_folder_map WHERE id = ?", (int(map_id),))
            row = cursor.fetchone()
            return int(row["folder_id"]) if row is not None else None

    def get_all_subtitle_files(self) -> list[dict]:
        """Return all non-trashed subtitle files under TDrive with resolved folder paths."""
        ext_clauses = " OR ".join("LOWER(m.name) LIKE ?" for _ in SUBTITLE_EXTENSIONS)
        ext_params = [f"%.{ext.lstrip('.')}" for ext in SUBTITLE_EXTENSIONS]
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            sql = f"""
            WITH RECURSIVE folder_tree(id, name, path) AS (
                SELECT id, name, name
                FROM folders
                WHERE parent_id IS NULL AND name = 'TDrive'
                UNION ALL
                SELECT f.id, f.name, ft.path || ' / ' || f.name
                FROM folders f
                JOIN folder_tree ft ON f.parent_id = ft.id
                WHERE f.name != 'Recycle Bin'
                  AND NOT EXISTS (
                      SELECT 1 FROM trash_metadata tm
                      WHERE tm.item_id = f.id AND tm.item_type = 'folder'
                  )
            )
            SELECT
                m.id AS map_id,
                m.file_id AS file_id,
                fl.hash AS file_hash,
                m.name AS name,
                m.folder_id AS folder_id,
                ft.name AS folder_name,
                ft.path AS folder_path,
                fl.size AS size,
                m.modif_date AS modif_date
            FROM file_folder_map m
            JOIN files fl ON m.file_id = fl.id
            JOIN folder_tree ft ON m.folder_id = ft.id
            WHERE ({ext_clauses})
              AND NOT EXISTS (
                  SELECT 1 FROM trash_metadata tm
                  WHERE tm.item_id = m.id AND tm.item_type = 'file'
              )
            ORDER BY m.name COLLATE NOCASE ASC
            """
            cursor.execute(sql, ext_params)
            rows = cursor.fetchall()
        am_pm = self._get_time_period_labels()
        return [self._format_audio_row(row, am_pm=am_pm) for row in rows]

