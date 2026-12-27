"""Default infrastructure adapter implementing MediaChunkMetadataPort."""

from typing import Any, Dict, Optional

from core_app.core import crypto_handler, utils
from core_app.infrastructure.database.forward_db import ForwardRepository
from core_app.infrastructure.database.main_db.database import DatabaseConnection, FOLDER_TYPE_SHARED_ROOT
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.infrastructure.telegram import telegram_comms
from core_app.migrations import decrypt_with_migrations


class DefaultMediaChunkMetadataAdapter:
    """Bridges preview and stream buffer services to SQLite, Telethon, and crypto helpers."""

    def __init__(self, db_handler: Optional[DatabaseConnection] = None):
        self._db = db_handler

    def get_folder_files_for_thumbnails(self, folder_id: int, *, only_with_thumb: bool = False) -> list[Any]:
        db = DatabaseConnection()
        with db.locked_connection() as conn:
            cur = conn.cursor()
            if only_with_thumb:
                cur.execute(
                    """
                    SELECT m.id as map_id, m.file_id, f.thumb_src_folder_id, f.has_thumb,
                           f.thumb_pack_msg_id, f.thumb_offset, f.thumb_length
                    FROM file_folder_map m
                    JOIN files f ON m.file_id = f.id
                    WHERE m.folder_id = ? AND f.has_thumb = 1
                    """,
                    (folder_id,),
                )
            else:
                cur.execute(
                    """
                    SELECT m.id as map_id, m.file_id, f.thumb_src_folder_id, f.has_thumb,
                           f.thumb_pack_msg_id, f.thumb_offset, f.thumb_length
                    FROM file_folder_map m
                    JOIN files f ON m.file_id = f.id
                    WHERE m.folder_id = ?
                    """,
                    (folder_id,),
                )
            return cur.fetchall()

    def get_folder_thumbs_versions(self, folder_ids: list[int]) -> list[Any]:
        if not folder_ids:
            return []
        db = DatabaseConnection()
        rows: list[Any] = []
        with db.locked_connection() as conn:
            cur = conn.cursor()
            for i in range(0, len(folder_ids), 900):
                batch = folder_ids[i : i + 900]
                placeholders = ",".join("?" for _ in batch)
                cur.execute(
                    f"SELECT id, thumbs_db_msg_id FROM folders WHERE id IN ({placeholders})",
                    batch,
                )
                rows.extend(cur.fetchall())
        return rows

    def get_folder_thumb_packages(self, folder_ids: list[int]) -> list[Any]:
        if not folder_ids:
            return []
        db = DatabaseConnection()
        rows: list[Any] = []
        with db.locked_connection() as conn:
            cur = conn.cursor()
            for i in range(0, len(folder_ids), 900):
                batch = folder_ids[i : i + 900]
                placeholders = ",".join("?" for _ in batch)
                cur.execute(
                    f"SELECT id, thumbs_db_msg_id, thumbs_db_hash FROM folders WHERE id IN ({placeholders})",
                    batch,
                )
                rows.extend(cur.fetchall())
        return rows

    def get_thumb_packs(self, pack_msg_ids: list[int]) -> list[Any]:
        """Return thumb_packs metadata rows for the requested pack message IDs."""
        if not pack_msg_ids:
            return []
        db = DatabaseConnection()
        rows: list[Any] = []
        with db.locked_connection() as conn:
            cur = conn.cursor()
            for i in range(0, len(pack_msg_ids), 900):
                batch = pack_msg_ids[i : i + 900]
                placeholders = ",".join("?" for _ in batch)
                cur.execute(
                    f"SELECT msg_id, pack_hash, total_entries, total_bytes "
                    f"FROM thumb_packs WHERE msg_id IN ({placeholders})",
                    batch,
                )
                rows.extend(cur.fetchall())
        return rows

    def get_active_file_preview_info(self, map_id: int) -> Any:
        db = DatabaseConnection()
        FileRepository(db)
        FolderRepository(db)
        TrashRepository(db)
        with db.locked_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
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
                SELECT f.preview_msg_id, f.preview_hash, f.id as content_id, f.hash as file_hash, f.size, f.forward_key
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                WHERE m.id = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM trash_metadata tm
                      WHERE tm.item_id = m.id AND tm.item_type = 'file'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM ancestors a
                      WHERE a.name = 'Recycle Bin'
                         OR EXISTS (
                             SELECT 1 FROM trash_metadata tm
                             WHERE tm.item_id = a.id AND tm.item_type = 'folder'
                         )
                  )
                """,
                (map_id, map_id),
            )
            return cur.fetchone()

    def get_refresh_video_info(self, map_id: int) -> Optional[Dict[str, Any]]:
        db = DatabaseConnection()
        with db.locked_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                WITH RECURSIVE ancestors(id, parent_id, name, folder_type) AS (
                    SELECT fd.id, fd.parent_id, fd.name, fd.folder_type
                    FROM file_folder_map m
                    JOIN folders fd ON m.folder_id = fd.id
                    WHERE m.id = ?
                    UNION ALL
                    SELECT p.id, p.parent_id, p.name, p.folder_type
                    FROM folders p
                    JOIN ancestors a ON a.parent_id = p.id
                )
                SELECT f.id as content_id, m.folder_id, m.name, f.size,
                       f.thumb_src_folder_id, COALESCE(f.has_thumb, 0) as has_thumb,
                       f.thumb_pack_msg_id,
                       EXISTS (
                           SELECT 1 FROM ancestors a
                           WHERE a.folder_type = ?
                       ) as in_shared_zone
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                WHERE m.id = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM trash_metadata tm
                      WHERE tm.item_id = m.id AND tm.item_type = 'file'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM ancestors a
                      WHERE a.name = 'Recycle Bin'
                         OR EXISTS (
                             SELECT 1 FROM trash_metadata tm
                             WHERE tm.item_id = a.id AND tm.item_type = 'folder'
                         )
                  )
                """,
                (map_id, FOLDER_TYPE_SHARED_ROOT, map_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "content_id": row["content_id"],
                "folder_id": row["folder_id"],
                "name": row["name"],
                "size": row["size"],
                "thumb_src_folder_id": row["thumb_src_folder_id"],
                "has_thumb": row["has_thumb"],
                "thumb_pack_msg_id": row["thumb_pack_msg_id"],
                "in_shared_zone": bool(row["in_shared_zone"]),
            }

    def mark_file_has_thumb(self, content_id: int) -> None:
        db = DatabaseConnection()
        with db.batch_write():
            with db.transaction() as conn:
                cur = conn.cursor()
                if hasattr(db, "_execute_write"):
                    db._execute_write(
                        cur,
                        "UPDATE files SET has_thumb = 1 WHERE id = ? AND COALESCE(has_thumb, 0) != 1",
                        (content_id,),
                        score=1,
                    )
                else:
                    cur.execute(
                        "UPDATE files SET has_thumb = 1 WHERE id = ? AND COALESCE(has_thumb, 0) != 1",
                        (content_id,),
                    )

    def get_file_forward_key(self, content_id: int) -> Optional[str]:
        db = DatabaseConnection()
        with db.locked_connection() as conn:
            row = conn.execute("SELECT forward_key FROM files WHERE id = ?", (int(content_id),)).fetchone()
            return row[0] if row else None

    def get_active_file_info(self, map_id: int) -> Optional[Dict[str, Any]]:
        db = DatabaseConnection()
        with db.locked_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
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
                SELECT f.id as content_id, f.size, f.hash, m.name, f.forward_key
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                WHERE m.id = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM trash_metadata tm
                      WHERE tm.item_id = m.id AND tm.item_type = 'file'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM ancestors a
                      WHERE a.name = 'Recycle Bin'
                         OR EXISTS (
                             SELECT 1 FROM trash_metadata tm
                             WHERE tm.item_id = a.id AND tm.item_type = 'folder'
                         )
                  )
                """,
                (map_id, map_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {
                "content_id": row[0],
                "size": row[1],
                "file_hash": row[2],
                "name": row[3],
                "forward_key": row[4],
            }

    def get_active_stream_file_info(self, map_id: int) -> Optional[Dict[str, Any]]:
        """Look up active stream/thumbnail metadata for a map_id via FileRepository."""
        db = self._db if self._db is not None else DatabaseConnection()
        return FileRepository(db).get_active_stream_file_info(map_id)

    def get_file_map_msg_info(self, map_id: int) -> Any:
        db = DatabaseConnection()
        with db.locked_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT f.map_msg_id, f.id as real_file_id
                FROM file_folder_map m
                JOIN files f ON m.file_id = f.id
                WHERE m.id = ?
                """,
                (map_id,),
            )
            return cur.fetchone()

    def get_forwarded_media_by_key(self, forward_key: str) -> Optional[Dict[str, Any]]:
        return ForwardRepository().get_media_by_key(forward_key)

    async def ensure_client_connected(self, shared_state: Any) -> Any:
        return await utils.ensure_client_connected(shared_state)

    async def download_data_as_bytes(
        self, client: Any, group_id: Any, msg_ids: list[int], expected_hash: str
    ) -> Optional[bytes]:
        return await telegram_comms.download_data_as_bytes(client, group_id, msg_ids, expected_hash)

    async def download_encrypted_chunk(
        self, client: Any, group_id: Any, msg_id: int, *, prefetched_msg: Any = None
    ) -> Optional[bytes]:
        if prefetched_msg is not None:
            return await telegram_comms.download_encrypted_chunk(
                client, group_id, msg_id, prefetched_msg=prefetched_msg
            )
        return await telegram_comms.download_encrypted_chunk(client, group_id, msg_id)

    async def download_chunk_progressive(
        self,
        client: Any,
        group_id: Any,
        msg_id: int,
        key: bytes,
        *,
        prefetched_msg: Any = None,
        on_subblock: Any = None,
        file_hash: str = "",
    ) -> tuple[Optional[bytes], Optional[bytes]]:
        return await telegram_comms.download_chunk_progressive(
            client,
            group_id,
            msg_id,
            key,
            prefetched_msg=prefetched_msg,
            on_subblock=on_subblock,
            file_hash=file_hash,
        )

    def supports_progressive_download(self) -> bool:
        return callable(getattr(telegram_comms, "download_chunk_progressive", None))

    def decrypt_chunk(self, encrypted_data: bytes, file_hash: str) -> bytes:
        key = self.derive_chunk_key(file_hash)
        return decrypt_with_migrations(encrypted_data, key, "file_chunk", file_hash[:32], file_hash[-32:])

    def derive_chunk_key(self, file_hash: str) -> bytes:
        return crypto_handler.generate_key(file_hash[:32], file_hash[-32:])

    def set_chunk_retry_policy(self, policy: tuple[int, float]) -> Any:
        missing_var = getattr(telegram_comms, "_PROGRESSIVE_MISSING_CHUNK", None)
        if missing_var is not None and callable(getattr(missing_var, "set", None)):
            missing_var.set(None)
        retry_var = getattr(telegram_comms, "_CHUNK_RETRY_POLICY", None)
        if retry_var is None or not callable(getattr(retry_var, "set", None)):
            return None
        return retry_var.set(policy)

    def reset_chunk_retry_policy(self, token: Any) -> None:
        missing_var = getattr(telegram_comms, "_PROGRESSIVE_MISSING_CHUNK", None)
        if missing_var is not None and callable(getattr(missing_var, "set", None)):
            missing_var.set(None)
        if token is None:
            return
        retry_var = getattr(telegram_comms, "_CHUNK_RETRY_POLICY", None)
        if retry_var is not None and callable(getattr(retry_var, "reset", None)):
            retry_var.reset(token)
