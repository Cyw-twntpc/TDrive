"""Repository for managing rotating forward channels and deduplicated forwarded media records."""

import hashlib
import logging
import time
from typing import Any, Dict, List, Optional, Set

from .forward_database import ForwardDatabaseConnection

logger = logging.getLogger(__name__)


def compute_forward_key(
    tg_file_unique_id: Optional[str],
    src_chat_id: int,
    src_msg_id: int,
    *,
    channel_index: Optional[int] = None,
    forward_msg_id: Optional[int] = None,
) -> str:
    """Compute a deterministic immutable cross-DB key independent of local autoincrement IDs."""
    uid = str(tg_file_unique_id or "").strip()
    if uid:
        seed = f"tgfwd:uid:{uid}"
    elif src_chat_id or src_msg_id:
        seed = f"tgfwd:src:{int(src_chat_id)}:{int(src_msg_id)}"
    else:
        seed = f"tgfwd:msg:{int(channel_index or 0)}:{int(forward_msg_id or 0)}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


class ForwardRepository:
    """Data access layer for forward_channels and forwarded_media tables."""

    def __init__(self, db_connection: Optional[ForwardDatabaseConnection] = None):
        self.db = db_connection if db_connection is not None else ForwardDatabaseConnection()

    @property
    def _db_lock(self):
        return self.db._db_lock

    def _get_conn(self):
        return self.db._get_conn()

    def _execute_write(self, cursor, sql: str, params: tuple, score: int = 1):
        return self.db._execute_write(cursor, sql, params, score=score)

    @staticmethod
    def _row_to_channel_dict(row) -> Dict[str, Any]:
        return {
            "channel_index": int(row["channel_index"]),
            "telegram_channel_id": int(row["telegram_channel_id"]),
            "channel_title": str(row["channel_title"]),
            "created_at": float(row["created_at"]),
            "msg_count": int(row["msg_count"] or 0),
            "is_active": bool(row["is_active"]),
        }

    @staticmethod
    def _row_to_media_dict(row) -> Dict[str, Any]:
        return {
            "id": int(row["id"]),
            "forward_key": str(row["forward_key"]),
            "channel_index": int(row["channel_index"]),
            "telegram_channel_id": int(row["telegram_channel_id"]),
            "forward_msg_id": int(row["forward_msg_id"]),
            "src_chat_id": int(row["src_chat_id"]),
            "src_msg_id": int(row["src_msg_id"]),
            "tg_file_unique_id": row["tg_file_unique_id"],
            "media_type": str(row["media_type"]),
            "mime_type": row["mime_type"],
            "duration_sec": float(row["duration_sec"] or 0.0),
            "width": int(row["width"] or 0),
            "height": int(row["height"] or 0),
            "file_size": int(row["file_size"] or 0),
            "created_at": float(row["created_at"]),
        }

    def get_active_channel(self) -> Optional[Dict[str, Any]]:
        """Return the currently active forward channel record, or None if none is registered."""
        with self._db_lock:
            cursor = self._get_conn().cursor()
            cursor.execute(
                "SELECT * FROM forward_channels WHERE is_active = 1 ORDER BY channel_index DESC LIMIT 1"
            )
            row = cursor.fetchone()
            return self._row_to_channel_dict(row) if row else None

    def get_channel_by_index(self, channel_index: int) -> Optional[Dict[str, Any]]:
        """Return a forward channel record by its 1-based channel_index."""
        with self._db_lock:
            cursor = self._get_conn().cursor()
            cursor.execute("SELECT * FROM forward_channels WHERE channel_index = ?", (int(channel_index),))
            row = cursor.fetchone()
            return self._row_to_channel_dict(row) if row else None

    def list_channels(self) -> List[Dict[str, Any]]:
        """Return all registered forward channels ordered by channel_index."""
        with self._db_lock:
            cursor = self._get_conn().cursor()
            cursor.execute("SELECT * FROM forward_channels ORDER BY channel_index ASC")
            return [self._row_to_channel_dict(r) for r in cursor.fetchall()]

    def get_all_channel_ids(self) -> Set[int]:
        """Return the set of all internal Telegram forward channel IDs to hide from browsing."""
        with self._db_lock:
            cursor = self._get_conn().cursor()
            cursor.execute("SELECT telegram_channel_id FROM forward_channels")
            return {int(row["telegram_channel_id"]) for row in cursor.fetchall()}

    def register_channel(
        self,
        telegram_channel_id: int,
        channel_title: str,
        channel_index: Optional[int] = None,
        make_active: bool = True,
        created_at: Optional[float] = None,
    ) -> int:
        """Register a private forward channel and optionally mark it as active."""
        ts = float(created_at) if created_at is not None else time.time()
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT channel_index FROM forward_channels WHERE telegram_channel_id = ?",
                    (int(telegram_channel_id),),
                )
                existing = cursor.fetchone()
                if existing:
                    resolved_idx = int(existing["channel_index"])
                    if make_active:
                        self._execute_write(
                            cursor,
                            "UPDATE forward_channels SET is_active = CASE WHEN channel_index = ? THEN 1 ELSE 0 END",
                            (resolved_idx,),
                            score=1,
                        )
                    return resolved_idx

                if channel_index is None:
                    cursor.execute("SELECT COALESCE(MAX(channel_index), 0) AS max_idx FROM forward_channels")
                    max_row = cursor.fetchone()
                    resolved_idx = int(max_row["max_idx"] or 0) + 1
                else:
                    resolved_idx = int(channel_index)

                if make_active:
                    self._execute_write(
                        cursor,
                        "UPDATE forward_channels SET is_active = 0 WHERE is_active != 0",
                        (),
                        score=1,
                    )

                self._execute_write(
                    cursor,
                    """
                    INSERT INTO forward_channels (
                        channel_index, telegram_channel_id, channel_title, created_at, msg_count, is_active
                    ) VALUES (?, ?, ?, ?, 0, ?)
                    """,
                    (resolved_idx, int(telegram_channel_id), str(channel_title), ts, 1 if make_active else 0),
                    score=2,
                )
                return resolved_idx

    def increment_msg_count(self, channel_index: int, delta: int = 1) -> None:
        """Adjust msg_count on a forward channel (clamped at zero)."""
        with self.db.transaction() as conn:
            cursor = conn.cursor()
            self._execute_write(
                cursor,
                "UPDATE forward_channels SET msg_count = MAX(0, COALESCE(msg_count, 0) + ?) WHERE channel_index = ?",
                (int(delta), int(channel_index)),
                score=1,
            )

    def rotate_active_channel(self, telegram_channel_id: int, channel_title: str) -> int:
        """Register a new forward channel and atomically promote it to active."""
        return self.register_channel(
            telegram_channel_id=telegram_channel_id,
            channel_title=channel_title,
            channel_index=None,
            make_active=True,
        )

    def find_by_unique_id(self, tg_file_unique_id: str) -> Optional[Dict[str, Any]]:
        """Look up an existing forwarded media record by Telegram unique file ID."""
        if not tg_file_unique_id:
            return None
        with self._db_lock:
            cursor = self._get_conn().cursor()
            cursor.execute(
                """
                SELECT fm.*, fc.telegram_channel_id
                FROM forwarded_media fm
                JOIN forward_channels fc ON fm.channel_index = fc.channel_index
                WHERE fm.tg_file_unique_id = ?
                ORDER BY fm.id ASC
                LIMIT 1
                """,
                (str(tg_file_unique_id),),
            )
            row = cursor.fetchone()
            return self._row_to_media_dict(row) if row else None

    def find_by_source(self, src_chat_id: int, src_msg_id: int) -> Optional[Dict[str, Any]]:
        """Look up an existing forwarded media record by source (chat_id, msg_id)."""
        with self._db_lock:
            cursor = self._get_conn().cursor()
            cursor.execute(
                """
                SELECT fm.*, fc.telegram_channel_id
                FROM forwarded_media fm
                JOIN forward_channels fc ON fm.channel_index = fc.channel_index
                WHERE fm.src_chat_id = ? AND fm.src_msg_id = ?
                ORDER BY fm.id ASC
                LIMIT 1
                """,
                (int(src_chat_id), int(src_msg_id)),
            )
            row = cursor.fetchone()
            return self._row_to_media_dict(row) if row else None

    def get_media_by_key(self, forward_key: str) -> Optional[Dict[str, Any]]:
        """Resolve a forwarded_media row and its host telegram_channel_id by immutable forward_key."""
        if not forward_key:
            return None
        with self._db_lock:
            cursor = self._get_conn().cursor()
            cursor.execute(
                """
                SELECT fm.*, fc.telegram_channel_id
                FROM forwarded_media fm
                JOIN forward_channels fc ON fm.channel_index = fc.channel_index
                WHERE fm.forward_key = ?
                """,
                (str(forward_key),),
            )
            row = cursor.fetchone()
            return self._row_to_media_dict(row) if row else None

    def add_forwarded_media(
        self,
        channel_index: int,
        forward_msg_id: int,
        src_chat_id: int,
        src_msg_id: int,
        media_type: str,
        file_size: int,
        tg_file_unique_id: Optional[str] = None,
        mime_type: Optional[str] = None,
        duration_sec: float = 0.0,
        width: int = 0,
        height: int = 0,
        created_at: Optional[float] = None,
        forward_key: Optional[str] = None,
    ) -> str:
        """Insert a forwarded_media record idempotently and return its immutable forward_key."""
        ts = float(created_at) if created_at is not None else time.time()
        resolved_key = str(forward_key) if forward_key else compute_forward_key(
            tg_file_unique_id,
            int(src_chat_id),
            int(src_msg_id),
            channel_index=int(channel_index),
            forward_msg_id=int(forward_msg_id),
        )
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT forward_key FROM forwarded_media WHERE forward_key = ? LIMIT 1",
                    (resolved_key,),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    return str(existing["forward_key"])
                self._execute_write(
                    cursor,
                    """
                    INSERT INTO forwarded_media (
                        forward_key, channel_index, forward_msg_id, src_chat_id, src_msg_id,
                        tg_file_unique_id, media_type, mime_type, duration_sec,
                        width, height, file_size, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        resolved_key,
                        int(channel_index),
                        int(forward_msg_id),
                        int(src_chat_id),
                        int(src_msg_id),
                        tg_file_unique_id,
                        str(media_type),
                        mime_type,
                        float(duration_sec or 0.0),
                        int(width or 0),
                        int(height or 0),
                        int(file_size),
                        ts,
                    ),
                    score=2,
                )
                self._execute_write(
                    cursor,
                    "UPDATE forward_channels SET msg_count = COALESCE(msg_count, 0) + 1 WHERE channel_index = ?",
                    (int(channel_index),),
                    score=1,
                )
                return resolved_key

    def delete_media_by_key(self, forward_key: str) -> Optional[Dict[str, Any]]:
        """Delete a forwarded_media record by forward_key, decrement channel msg_count, and return deleted metadata."""
        if not forward_key:
            return None
        key_str = str(forward_key)
        with self.db.batch_write():
            with self.db.transaction() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    SELECT fm.*, fc.telegram_channel_id
                    FROM forwarded_media fm
                    JOIN forward_channels fc ON fm.channel_index = fc.channel_index
                    WHERE fm.forward_key = ?
                    """,
                    (key_str,),
                )
                row = cursor.fetchone()
                if not row:
                    return None
                record = self._row_to_media_dict(row)
                self._execute_write(
                    cursor,
                    "DELETE FROM forwarded_media WHERE forward_key = ?",
                    (key_str,),
                    score=2,
                )
                self._execute_write(
                    cursor,
                    "UPDATE forward_channels SET msg_count = MAX(0, COALESCE(msg_count, 0) - 1) WHERE channel_index = ?",
                    (record["channel_index"],),
                    score=1,
                )
                return record
