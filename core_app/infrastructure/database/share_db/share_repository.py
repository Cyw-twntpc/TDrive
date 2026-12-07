"""Repository for managing created share packages and relay file deduplication."""

import json
import logging
import math
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from .share_database import ShareDatabaseConnection

logger = logging.getLogger(__name__)


class ShareRepository:
    """Data access layer for shares, relay_files, and share_file_refs tables."""

    def __init__(self, db_connection: Optional[ShareDatabaseConnection] = None):
        self.db = db_connection if db_connection is not None else ShareDatabaseConnection()

    @property
    def _db_lock(self):
        return self.db._db_lock

    def _get_conn(self):
        return self.db._get_conn()

    def _execute_write(self, cursor, sql: str, params: tuple, score: int = 1):
        return self.db._execute_write(cursor, sql, params, score=score)

    @staticmethod
    def _format_size(bytes_num: float | int | None) -> str:
        if not isinstance(bytes_num, (int, float)) or bytes_num is None or bytes_num <= 0:
            return "0 B"
        k = 1024
        sizes = ["B", "KB", "MB", "GB", "TB"]
        idx = min(int(math.floor(math.log(bytes_num, k))), len(sizes) - 1)
        if idx == 0:
            return f"{bytes_num:.0f} {sizes[idx]}"
        return f"{bytes_num / (k ** idx):.1f} {sizes[idx]}"

    @staticmethod
    def _format_timestamp(ts: float | None) -> str:
        if ts is None:
            return "-"
        try:
            dt_obj = datetime.fromtimestamp(ts)
            return dt_obj.strftime("%Y/%m/%d %H:%M")
        except Exception as exc:
            logger.warning("Failed to format share timestamp %s: %s", ts, exc)
            return "-"

    def _row_to_share_dict(self, row) -> Dict[str, Any]:
        try:
            preview = json.loads(row["structure_preview_json"] or "[]")
        except (TypeError, ValueError):
            preview = []
        raw_size = row["total_size"] or 0
        created_at = row["created_at"]
        return {
            "id": row["id"],
            "share_token": row["share_token"],
            "title": row["title"],
            "pkg_msg_id": row["pkg_msg_id"],
            "relay_channel_id": row["relay_channel_id"],
            "item_count": row["item_count"],
            "folder_count": row["folder_count"],
            "file_count": row["file_count"],
            "raw_size": raw_size,
            "size": self._format_size(raw_size),
            "structure_preview": preview,
            "created_at": created_at,
            "created_at_display": self._format_timestamp(created_at),
        }

    def get_relay_files_by_hashes(self, file_hashes: List[str]) -> Dict[str, Dict[str, Any]]:
        """Return a mapping of file_hash -> stored relay chunk/preview metadata for deduplication."""
        unique_hashes = [h for h in dict.fromkeys(file_hashes or []) if h]
        if not unique_hashes:
            return {}

        results: Dict[str, Dict[str, Any]] = {}
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            for i in range(0, len(unique_hashes), 900):
                batch = unique_hashes[i:i + 900]
                placeholders = ",".join("?" for _ in batch)
                cursor.execute(
                    f"SELECT file_hash, size, relay_chunk_msg_ids_json, relay_preview_msg_id, preview_hash "
                    f"FROM relay_files WHERE file_hash IN ({placeholders})",
                    batch,
                )
                for row in cursor.fetchall():
                    try:
                        chunks = json.loads(row["relay_chunk_msg_ids_json"] or "[]")
                    except (TypeError, ValueError):
                        chunks = []
                    results[row["file_hash"]] = {
                        "file_hash": row["file_hash"],
                        "size": row["size"],
                        "relay_chunks": chunks,
                        "relay_preview_msg_id": row["relay_preview_msg_id"],
                        "preview_hash": row["preview_hash"],
                    }
        return results

    def upsert_relay_file(
        self,
        file_hash: str,
        size: float,
        relay_chunks: List[List[Any]],
        relay_preview_msg_id: Optional[int] = None,
        preview_hash: Optional[str] = None,
    ) -> None:
        """Persist or update forwarded relay message IDs for a file_hash."""
        chunks_json = json.dumps(relay_chunks, separators=(",", ":"))
        now_ts = time.time()
        with self.db.transaction() as conn:
            cursor = conn.cursor()
            self._execute_write(
                cursor,
                """
                INSERT INTO relay_files
                (file_hash, size, relay_chunk_msg_ids_json, relay_preview_msg_id, preview_hash, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(file_hash) DO UPDATE SET
                    size = excluded.size,
                    relay_chunk_msg_ids_json = excluded.relay_chunk_msg_ids_json,
                    relay_preview_msg_id = excluded.relay_preview_msg_id,
                    preview_hash = excluded.preview_hash,
                    created_at = excluded.created_at
                """,
                (file_hash, size, chunks_json, relay_preview_msg_id, preview_hash, now_ts),
                score=1,
            )

    def upsert_relay_files_batch(self, records: List[Dict[str, Any]]) -> None:
        """Persist or update multiple forwarded relay_files entries in a single batch transaction."""
        if not records:
            return
        now_ts = time.time()
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                for rec in records:
                    chunks_json = json.dumps(rec.get("relay_chunks") or [], separators=(",", ":"))
                    self._execute_write(
                        cursor,
                        """
                        INSERT INTO relay_files
                        (file_hash, size, relay_chunk_msg_ids_json, relay_preview_msg_id, preview_hash, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(file_hash) DO UPDATE SET
                            size = excluded.size,
                            relay_chunk_msg_ids_json = excluded.relay_chunk_msg_ids_json,
                            relay_preview_msg_id = excluded.relay_preview_msg_id,
                            preview_hash = excluded.preview_hash,
                            created_at = excluded.created_at
                        """,
                        (
                            rec["file_hash"],
                            rec["size"],
                            chunks_json,
                            rec.get("relay_preview_msg_id"),
                            rec.get("preview_hash"),
                            now_ts,
                        ),
                        score=1,
                    )

    @staticmethod
    def _extract_relay_msg_ids(chunks_json: Optional[str], preview_msg_id: Optional[int]) -> List[int]:
        """Collect all Telegram message IDs belonging to a relay_files row."""
        ids: List[int] = []
        try:
            chunks = json.loads(chunks_json or "[]")
        except (TypeError, ValueError):
            chunks = []
        for chunk in chunks:
            if isinstance(chunk, list) and len(chunk) >= 2 and isinstance(chunk[1], int):
                ids.append(chunk[1])
            elif isinstance(chunk, int):
                ids.append(chunk)
        if preview_msg_id:
            ids.append(int(preview_msg_id))
        return ids

    def purge_unreferenced_relay_files(self, file_hashes: List[str]) -> None:
        """Remove unreferenced relay_files entries (e.g. after rolling back a failed create_share)."""
        unique_hashes = [h for h in dict.fromkeys(file_hashes or []) if h]
        if not unique_hashes:
            return
        with self.db.batch_write():
            conn = self._get_conn()
            cursor = conn.cursor()
            for fhash in unique_hashes:
                cursor.execute("SELECT 1 FROM share_file_refs WHERE file_hash = ? LIMIT 1", (fhash,))
                if cursor.fetchone() is None:
                    self._execute_write(
                        cursor,
                        "DELETE FROM relay_files WHERE file_hash = ?",
                        (fhash,),
                        score=1,
                    )

    def delete_relay_file(self, file_hash: str) -> None:
        """Remove a stale relay_files deduplication entry so it can be re-forwarded."""
        if not file_hash:
            return
        with self.db.transaction() as conn:
            self._execute_write(
                conn.cursor(),
                "DELETE FROM relay_files WHERE file_hash = ?",
                (file_hash,),
                score=1,
            )

    def create_share_record(
        self,
        share_token: str,
        title: str,
        pkg_msg_id: int,
        relay_channel_id: int,
        item_count: int,
        folder_count: int,
        file_count: int,
        total_size: float,
        structure_preview: List[Dict[str, Any]],
        file_hashes: List[str],
    ) -> Dict[str, Any]:
        """Insert a share record and link all referenced file hashes inside a single batch transaction."""
        now_ts = time.time()
        preview_json = json.dumps(structure_preview or [], separators=(",", ":"), ensure_ascii=False)
        unique_hashes = [h for h in dict.fromkeys(file_hashes or []) if h]

        with self.db.batch_write():
            conn = self._get_conn()
            cursor = conn.cursor()
            self._execute_write(
                cursor,
                """
                INSERT INTO shares
                (share_token, title, pkg_msg_id, relay_channel_id, item_count, folder_count, file_count, total_size, structure_preview_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    share_token,
                    title,
                    pkg_msg_id,
                    relay_channel_id,
                    item_count,
                    folder_count,
                    file_count,
                    total_size,
                    preview_json,
                    now_ts,
                ),
                score=5,
            )
            share_id = cursor.lastrowid
            for fhash in unique_hashes:
                self._execute_write(
                    cursor,
                    "INSERT OR IGNORE INTO share_file_refs (share_id, file_hash) VALUES (?, ?)",
                    (share_id, fhash),
                    score=1,
                )
            cursor.execute("SELECT * FROM shares WHERE id = ?", (share_id,))
            row = cursor.fetchone()
            return self._row_to_share_dict(row)

    def list_shares(self) -> List[Dict[str, Any]]:
        """Return all share records ordered from newest to oldest."""
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM shares ORDER BY created_at DESC, id DESC")
            return [self._row_to_share_dict(row) for row in cursor.fetchall()]

    def get_share(self, share_id: int) -> Optional[Dict[str, Any]]:
        """Fetch a single share record by ID."""
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM shares WHERE id = ?", (share_id,))
            row = cursor.fetchone()
            return self._row_to_share_dict(row) if row else None

    def plan_share_deletion(self, share_id: int) -> Optional[Dict[str, Any]]:
        """Compute package and unreferenced orphan relay message IDs without mutating share_db."""
        with self._db_lock:
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT id, pkg_msg_id, relay_channel_id FROM shares WHERE id = ?", (share_id,))
            share_row = cursor.fetchone()
            if not share_row:
                return None

            pkg_msg_id = int(share_row["pkg_msg_id"])
            relay_channel_id = int(share_row["relay_channel_id"])

            cursor.execute("SELECT file_hash FROM share_file_refs WHERE share_id = ?", (share_id,))
            linked_hashes = [r["file_hash"] for r in cursor.fetchall()]

            orphan_msg_ids: List[int] = []
            for fhash in linked_hashes:
                cursor.execute(
                    "SELECT 1 FROM share_file_refs WHERE file_hash = ? AND share_id != ? LIMIT 1",
                    (fhash, share_id),
                )
                if cursor.fetchone() is not None:
                    continue
                cursor.execute(
                    "SELECT relay_chunk_msg_ids_json, relay_preview_msg_id FROM relay_files WHERE file_hash = ?",
                    (fhash,),
                )
                rf_row = cursor.fetchone()
                if rf_row:
                    orphan_msg_ids.extend(
                        self._extract_relay_msg_ids(rf_row["relay_chunk_msg_ids_json"], rf_row["relay_preview_msg_id"])
                    )

            dedup_orphans = list(dict.fromkeys(mid for mid in orphan_msg_ids if isinstance(mid, int) and mid > 0))
            all_msgs = list(dict.fromkeys([pkg_msg_id, *dedup_orphans]))
            return {
                "relay_channel_id": relay_channel_id,
                "pkg_msg_id": pkg_msg_id,
                "orphan_msg_ids": dedup_orphans,
                "all_msg_ids_to_delete": all_msgs,
            }

    def delete_share_and_collect_orphans(self, share_id: int) -> Optional[Dict[str, Any]]:
        """Delete a share record and return its package message plus unreferenced orphan relay message IDs."""
        with self.db.batch_write():
            conn = self._get_conn()
            cursor = conn.cursor()
            cursor.execute("SELECT id, pkg_msg_id, relay_channel_id FROM shares WHERE id = ?", (share_id,))
            share_row = cursor.fetchone()
            if not share_row:
                return None

            pkg_msg_id = int(share_row["pkg_msg_id"])
            relay_channel_id = int(share_row["relay_channel_id"])

            cursor.execute("SELECT file_hash FROM share_file_refs WHERE share_id = ?", (share_id,))
            linked_hashes = [r["file_hash"] for r in cursor.fetchall()]

            self._execute_write(cursor, "DELETE FROM share_file_refs WHERE share_id = ?", (share_id,), score=2)
            self._execute_write(cursor, "DELETE FROM shares WHERE id = ?", (share_id,), score=20)

            orphan_msg_ids: List[int] = []
            for fhash in linked_hashes:
                cursor.execute("SELECT 1 FROM share_file_refs WHERE file_hash = ? LIMIT 1", (fhash,))
                if cursor.fetchone() is not None:
                    continue

                cursor.execute(
                    "SELECT relay_chunk_msg_ids_json, relay_preview_msg_id FROM relay_files WHERE file_hash = ?",
                    (fhash,),
                )
                rf_row = cursor.fetchone()
                if rf_row:
                    orphan_msg_ids.extend(
                        self._extract_relay_msg_ids(rf_row["relay_chunk_msg_ids_json"], rf_row["relay_preview_msg_id"])
                    )

                self._execute_write(cursor, "DELETE FROM relay_files WHERE file_hash = ?", (fhash,), score=1)

            dedup_orphans = list(dict.fromkeys(mid for mid in orphan_msg_ids if isinstance(mid, int) and mid > 0))
            all_msgs = list(dict.fromkeys([pkg_msg_id, *dedup_orphans]))
            return {
                "relay_channel_id": relay_channel_id,
                "pkg_msg_id": pkg_msg_id,
                "orphan_msg_ids": dedup_orphans,
                "all_msg_ids_to_delete": all_msgs,
            }
