"""Read-only SQL repository encapsulating derived-data health maintenance queries."""

from typing import Any, Optional, Sequence

from core_app.infrastructure.database.main_db.database import FOLDER_TYPE_SHARED_ROOT
from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.migrations import IMAGE_THUMBNAIL_EXTENSIONS, VIDEO_THUMBNAIL_EXTENSIONS

_ACTIVE_FILES_CTE = """
WITH RECURSIVE
trashed_folders(id) AS (
    SELECT id FROM folders WHERE parent_id IS NULL AND name = 'Recycle Bin'
    UNION
    SELECT item_id FROM trash_metadata WHERE item_type = 'folder'
    UNION
    SELECT fd.id FROM folders fd JOIN trashed_folders tf ON fd.parent_id = tf.id
),
shared_folders(id) AS (
    SELECT id FROM folders WHERE folder_type = ?
    UNION ALL
    SELECT fd.id FROM folders fd JOIN shared_folders sf ON fd.parent_id = sf.id
)
"""

_ACTIVE_FILES_FILTER = """
m.folder_id NOT IN (SELECT id FROM trashed_folders)
AND m.folder_id NOT IN (SELECT id FROM shared_folders)
AND NOT EXISTS (
    SELECT 1 FROM trash_metadata tm WHERE tm.item_type = 'file' AND tm.item_id = m.id
)
AND NOT EXISTS (
    SELECT 1 FROM trash_metadata tm WHERE tm.item_type = 'folder' AND tm.item_id = m.folder_id
)
"""


def _build_ext_like_clause(extensions: Sequence[str] | frozenset[str] | set[str]) -> tuple[str, list[str]]:
    """Build a parameterized SQL suffix predicate for case-insensitive extension matching."""
    sorted_exts = sorted(str(ext).lower() for ext in extensions if ext)
    if not sorted_exts:
        return "", []
    clauses = " OR ".join("LOWER(m.name) LIKE ?" for _ in sorted_exts)
    params = [f"%{ext}" for ext in sorted_exts]
    return f"AND ({clauses})", params


class HealthQueryRepository(BaseRepository):
    """Provides active-file candidate and thumb-pack liveness queries for HealthMaintenanceService."""

    def __init__(self, db_connection=None, file_repo: Optional[FileRepository] = None):
        super().__init__(db_connection)
        self._file_repo = file_repo

    def _get_file_repo(self) -> FileRepository:
        if self._file_repo is None:
            self._file_repo = FileRepository(self.db)
        return self._file_repo

    @staticmethod
    def _category_predicate(category: str) -> tuple[str, str, list[str]]:
        if category == "legacy_thumb":
            return "COALESCE(f.has_thumb, 0) = 1 AND f.thumb_pack_msg_id IS NULL", "", []
        if category == "missing_thumb":
            ext_clause, ext_params = _build_ext_like_clause(
                IMAGE_THUMBNAIL_EXTENSIONS | VIDEO_THUMBNAIL_EXTENSIONS | {".pdf"}
            )
            return "COALESCE(f.has_thumb, 0) = 0 AND f.thumb_pack_msg_id IS NULL", ext_clause, ext_params
        if category == "missing_map_sender":
            return (
                "f.forward_key IS NULL AND f.map_msg_id IS NOT NULL AND f.map_sender_id IS NULL",
                "",
                [],
            )
        ext_clause, ext_params = _build_ext_like_clause(VIDEO_THUMBNAIL_EXTENSIONS)
        return (
            "f.forward_key IS NULL AND (f.preview_msg_id IS NULL OR COALESCE(f.preview_ver, 0) < 2)",
            ext_clause,
            ext_params,
        )

    def query_l2_candidates(
        self,
        category: str,
        cursor_file_id: int,
        limit: int,
        *,
        folder_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Query only unverified/non-compliant active files (excluding Shared Zone and Trash)."""
        folder_clause = "AND m.folder_id = ?" if folder_id is not None else "AND f.id > ?"
        folder_param = int(folder_id) if folder_id is not None else int(cursor_file_id)
        condition, ext_clause, ext_params = self._category_predicate(category)
        sql = f"""
        {_ACTIVE_FILES_CTE}
        SELECT f.id AS file_id, m.id AS map_id, m.folder_id, m.name, f.size, f.hash,
               f.map_msg_id, f.map_sender_id, f.forward_key, f.thumb_src_folder_id,
               f.thumb_pack_msg_id, f.preview_msg_id, f.preview_ver, COALESCE(f.has_thumb, 0) AS has_thumb
        FROM files f
        JOIN file_folder_map m ON m.file_id = f.id
        WHERE f.size > 0
          AND {condition}
          {ext_clause}
          AND {_ACTIVE_FILES_FILTER}
          {folder_clause}
        GROUP BY f.id
        ORDER BY f.id ASC
        LIMIT ?
        """
        params: list[Any] = [FOLDER_TYPE_SHARED_ROOT, *ext_params, folder_param, int(limit)]
        with self._db_lock:
            rows = self._get_conn().execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    def query_l2_candidates_by_hashes(
        self,
        category: str,
        hashes: set[str],
        limit: int,
    ) -> list[dict[str, Any]]:
        """Query specific active files matching due retry_backoff hashes below the watermark."""
        clean_hashes = sorted(h for h in hashes if h)[: max(0, int(limit))]
        if not clean_hashes:
            return []
        condition, ext_clause, ext_params = self._category_predicate(category)
        results: list[dict[str, Any]] = []
        with self._db_lock:
            conn = self._get_conn()
            for i in range(0, len(clean_hashes), 900):
                batch = clean_hashes[i : i + 900]
                placeholders = ",".join("?" for _ in batch)
                sql = f"""
                {_ACTIVE_FILES_CTE}
                SELECT f.id AS file_id, m.id AS map_id, m.folder_id, m.name, f.size, f.hash,
                       f.forward_key, f.thumb_src_folder_id, f.thumb_pack_msg_id,
                       f.preview_msg_id, f.preview_ver, COALESCE(f.has_thumb, 0) AS has_thumb
                FROM files f
                JOIN file_folder_map m ON m.file_id = f.id
                WHERE f.size > 0
                  AND {condition}
                  {ext_clause}
                  AND f.hash IN ({placeholders})
                  AND {_ACTIVE_FILES_FILTER}
                GROUP BY f.id
                ORDER BY f.id ASC
                """
                rows = conn.execute(sql, [FOLDER_TYPE_SHARED_ROOT, *ext_params, *batch]).fetchall()
                results.extend(dict(row) for row in rows)
                if len(results) >= limit:
                    break
        return results[:limit]

    def query_single_active_file(self, content_id: int) -> Optional[dict[str, Any]]:
        """Load one active file row by content_id for reactive repair."""
        sql = f"""
        {_ACTIVE_FILES_CTE}
        SELECT f.id AS file_id, m.id AS map_id, m.folder_id, m.name, f.size, f.hash,
               f.map_msg_id, f.map_sender_id, f.forward_key, f.thumb_src_folder_id,
               f.thumb_pack_msg_id, f.preview_msg_id, f.preview_ver, COALESCE(f.has_thumb, 0) AS has_thumb
        FROM files f
        JOIN file_folder_map m ON m.file_id = f.id
        WHERE f.id = ? AND {_ACTIVE_FILES_FILTER}
        LIMIT 1
        """
        with self._db_lock:
            row = self._get_conn().execute(sql, (FOLDER_TYPE_SHARED_ROOT, int(content_id))).fetchone()
        return dict(row) if row else None

    def query_active_files_in_pack(self, pack_msg_id: int) -> list[dict[str, Any]]:
        """Load active file metadata rows referencing a broken thumb_pack_msg_id."""
        sql = f"""
        {_ACTIVE_FILES_CTE}
        SELECT f.id AS file_id, m.id AS map_id, m.folder_id, m.name, f.size, f.hash,
               f.map_msg_id, f.map_sender_id, f.forward_key, f.thumb_src_folder_id,
               f.thumb_pack_msg_id, f.preview_msg_id, f.preview_ver, COALESCE(f.has_thumb, 0) AS has_thumb
        FROM files f
        JOIN file_folder_map m ON m.file_id = f.id
        WHERE f.thumb_pack_msg_id = ? AND {_ACTIVE_FILES_FILTER}
        GROUP BY f.id
        ORDER BY f.id ASC
        """
        with self._db_lock:
            rows = self._get_conn().execute(sql, (FOLDER_TYPE_SHARED_ROOT, int(pack_msg_id))).fetchall()
        return [dict(row) for row in rows]

    def query_active_files_by_map_ids(self, map_ids: Sequence[int]) -> list[dict[str, Any]]:
        """Load active (non-trashed, non-shared) file metadata rows for explicit map IDs, preserving order."""
        ordered_ids: list[int] = []
        seen: set[int] = set()
        for raw in map_ids or ():
            try:
                mid = int(raw)
            except (TypeError, ValueError):
                continue
            if mid > 0 and mid not in seen:
                seen.add(mid)
                ordered_ids.append(mid)
        if not ordered_ids:
            return []

        found_by_map_id: dict[int, dict[str, Any]] = {}
        with self._db_lock:
            conn = self._get_conn()
            for i in range(0, len(ordered_ids), 900):
                batch = ordered_ids[i : i + 900]
                placeholders = ",".join("?" for _ in batch)
                sql = f"""
                {_ACTIVE_FILES_CTE}
                SELECT f.id AS file_id, m.id AS map_id, m.folder_id, m.name, f.size, f.hash,
                       f.map_msg_id, f.map_sender_id, f.forward_key, f.thumb_src_folder_id,
                       f.thumb_pack_msg_id, f.preview_msg_id, f.preview_ver, COALESCE(f.has_thumb, 0) AS has_thumb
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                WHERE m.id IN ({placeholders})
                  AND {_ACTIVE_FILES_FILTER}
                """
                rows = conn.execute(sql, [FOLDER_TYPE_SHARED_ROOT, *batch]).fetchall()
                for row in rows:
                    found_by_map_id[int(row["map_id"])] = dict(row)

        return [found_by_map_id[mid] for mid in ordered_ids if mid in found_by_map_id]

    def compute_pack_liveness(self, pack_ids: Optional[Sequence[int]] = None) -> list[dict[str, Any]]:
        """Delegate thumb-pack liveness aggregation to FileRepository."""
        return self._get_file_repo().compute_pack_liveness(pack_ids)
