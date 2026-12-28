"""Persistent SQLite + blob store backing the simulated Telegram backend."""

from __future__ import annotations

import logging
import mimetypes
import os
from pathlib import Path
import random
import sqlite3
import string
import threading
import time
from typing import Any, Optional

from core_app.core.test_mode.config import TestModeConfig

logger = logging.getLogger(__name__)

MAIN_STORAGE_GROUP_ID = -1009000000001
RELAY_CHANNEL_ID = -1009000000002
DEFAULT_RELAY_INVITE_HASH = "tdrive_test_relay_hash"
DEFAULT_RELAY_INVITE_LINK = f"https://t.me/+{DEFAULT_RELAY_INVITE_HASH}"

_PHOTO_MARKER = type("ChatPhoto", (), {})()


def _infer_media_type(file_name: str, mime_type: str, force_document: bool = False) -> str:
    """Classify an uploaded payload as photo, video, audio, or document."""
    if force_document:
        return "document"
    lowered = (mime_type or "").lower()
    if lowered.startswith("image/"):
        return "photo"
    if lowered.startswith("video/"):
        return "video"
    if lowered.startswith("audio/"):
        return "audio"
    ext = os.path.splitext(file_name or "")[1].lower()
    if ext in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"):
        return "photo"
    if ext in (".mp4", ".mkv", ".webm", ".mov", ".avi"):
        return "video"
    if ext in (".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".opus"):
        return "audio"
    return "document"


def _normalize_channel_id(raw_id: int) -> int:
    """Convert any raw positive or negative channel ID to Telethon's ``-100...`` format."""
    val = int(raw_id)
    if str(val).startswith("-100"):
        return val
    return int(f"-100{abs(val)}")


class MockTelegramStore:
    """Thread-safe persistent store for simulated Telegram chats, messages, bots, and blobs."""

    def __init__(self, base_dir: Path | str, config: TestModeConfig):
        self.base_dir = Path(base_dir).resolve()
        self.blobs_dir = self.base_dir / "blobs"
        self.db_path = self.base_dir / "store.db"
        self.config = config
        self._lock = threading.RLock()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)

        self._conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()
        self._ensure_default_entities()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS chats (
                    chat_id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    chat_type TEXT NOT NULL,
                    username TEXT,
                    is_group INTEGER NOT NULL DEFAULT 0,
                    is_channel INTEGER NOT NULL DEFAULT 0,
                    is_self INTEGER NOT NULL DEFAULT 0,
                    broadcast INTEGER NOT NULL DEFAULT 0,
                    creator INTEGER NOT NULL DEFAULT 1,
                    forum INTEGER NOT NULL DEFAULT 0,
                    noforwards INTEGER NOT NULL DEFAULT 0,
                    ttl_period INTEGER NOT NULL DEFAULT 0,
                    mute_until INTEGER NOT NULL DEFAULT 0,
                    avatar_blob TEXT,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS topics (
                    chat_id INTEGER NOT NULL,
                    topic_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    icon_color INTEGER NOT NULL DEFAULT 7322096,
                    closed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (chat_id, topic_id)
                );
                CREATE TABLE IF NOT EXISTS messages (
                    chat_id INTEGER NOT NULL,
                    msg_id INTEGER NOT NULL,
                    sender_id INTEGER NOT NULL,
                    sender_is_bot INTEGER NOT NULL DEFAULT 0,
                    date_ts REAL NOT NULL,
                    text TEXT NOT NULL DEFAULT '',
                    reply_to_msg_id INTEGER,
                    topic_id INTEGER,
                    media_type TEXT,
                    file_name TEXT,
                    mime_type TEXT,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    duration_sec REAL NOT NULL DEFAULT 0,
                    width INTEGER NOT NULL DEFAULT 0,
                    height INTEGER NOT NULL DEFAULT 0,
                    doc_id INTEGER,
                    blob_name TEXT,
                    thumb_blob_name TEXT,
                    noforwards INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (chat_id, msg_id)
                );
                CREATE TABLE IF NOT EXISTS invites (
                    chat_id INTEGER NOT NULL,
                    invite_hash TEXT PRIMARY KEY,
                    link TEXT NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS bots (
                    bot_id INTEGER PRIMARY KEY,
                    username TEXT UNIQUE NOT NULL,
                    token TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_chat_date ON messages(chat_id, msg_id DESC);
                """
            )
            self._conn.commit()

    def _ensure_default_entities(self) -> None:
        now = time.time()
        self.upsert_chat(
            chat_id=MAIN_STORAGE_GROUP_ID,
            title="TDrive",
            chat_type="group",
            is_group=True,
            is_channel=True,
            broadcast=False,
            creator=True,
            updated_at=now,
        )
        self.upsert_chat(
            chat_id=RELAY_CHANNEL_ID,
            title="TDrive_Share",
            chat_type="channel",
            is_group=False,
            is_channel=True,
            broadcast=True,
            creator=True,
            updated_at=now,
        )
        self.ensure_invite(RELAY_CHANNEL_ID, DEFAULT_RELAY_INVITE_HASH, DEFAULT_RELAY_INVITE_LINK)
        self.ensure_worker_bots(self.config.transfer.worker_bot_count)

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error as exc:
                logger.debug("MockTelegramStore close warning: %s", exc)

    # --- Meta ---

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (str(key),)).fetchone()
            return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(key), str(value)),
            )
            self._conn.commit()

    # --- Blobs ---

    def write_blob(self, blob_name: str, data: bytes) -> str:
        """Atomically persist raw bytes under ``blobs/<blob_name>``."""
        target = self.blobs_dir / blob_name
        tmp = self.blobs_dir / f".{blob_name}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            with open(tmp, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
            return blob_name
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def read_blob_bytes(self, blob_name: Optional[str]) -> Optional[bytes]:
        if not blob_name:
            return None
        path = self.blobs_dir / blob_name
        if not path.is_file():
            return None
        return path.read_bytes()

    def read_blob_range(self, blob_name: Optional[str], offset: int = 0, length: Optional[int] = None) -> bytes:
        if not blob_name:
            return b""
        path = self.blobs_dir / blob_name
        if not path.is_file():
            return b""
        with open(path, "rb") as handle:
            if offset > 0:
                handle.seek(int(offset))
            return handle.read(int(length)) if length is not None else handle.read()

    def _cleanup_unreferenced_blobs(self, candidate_names: set[str]) -> None:
        """Delete blob files that are no longer referenced by any message or chat avatar."""
        for name in candidate_names:
            if not name:
                continue
            ref_msg = self._conn.execute(
                "SELECT 1 FROM messages WHERE blob_name = ? OR thumb_blob_name = ? LIMIT 1",
                (name, name),
            ).fetchone()
            ref_chat = self._conn.execute(
                "SELECT 1 FROM chats WHERE avatar_blob = ? LIMIT 1",
                (name,),
            ).fetchone()
            if ref_msg is None and ref_chat is None:
                path = self.blobs_dir / name
                if path.is_file():
                    try:
                        path.unlink()
                    except OSError:
                        pass

    # --- Chats & Topics ---

    def upsert_chat(
        self,
        *,
        chat_id: int,
        title: str,
        chat_type: str,
        username: Optional[str] = None,
        is_group: bool = False,
        is_channel: bool = False,
        is_self: bool = False,
        broadcast: bool = False,
        creator: bool = True,
        forum: bool = False,
        noforwards: bool = False,
        ttl_period: int = 0,
        mute_until: int = 0,
        avatar_bytes: Optional[bytes] = None,
        pinned: bool = False,
        updated_at: Optional[float] = None,
    ) -> int:
        cid = int(chat_id)
        ts = float(updated_at if updated_at is not None else time.time())
        with self._lock:
            existing = self._conn.execute("SELECT avatar_blob FROM chats WHERE chat_id = ?", (cid,)).fetchone()
            avatar_blob = existing["avatar_blob"] if existing else None
            if avatar_bytes is not None:
                avatar_blob = self.write_blob(f"avatar_{cid}.bin", avatar_bytes)
            self._conn.execute(
                """
                INSERT INTO chats (
                    chat_id, title, chat_type, username, is_group, is_channel, is_self,
                    broadcast, creator, forum, noforwards, ttl_period, mute_until,
                    avatar_blob, pinned, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    title = excluded.title,
                    chat_type = excluded.chat_type,
                    username = COALESCE(excluded.username, chats.username),
                    avatar_blob = COALESCE(excluded.avatar_blob, chats.avatar_blob),
                    forum = excluded.forum,
                    noforwards = excluded.noforwards,
                    pinned = excluded.pinned
                """,
                (
                    cid,
                    title,
                    chat_type,
                    username,
                    1 if is_group else 0,
                    1 if is_channel else 0,
                    1 if is_self else 0,
                    1 if broadcast else 0,
                    1 if creator else 0,
                    1 if forum else 0,
                    1 if noforwards else 0,
                    int(ttl_period),
                    int(mute_until),
                    avatar_blob,
                    1 if pinned else 0,
                    ts,
                ),
            )
            self._conn.commit()
        return cid

    def create_channel(self, title: str, *, megagroup: bool = False, broadcast: bool = True) -> dict[str, Any]:
        """Allocate a new unique ``-1009...`` channel ID and persist it."""
        with self._lock:
            seq = int(self.get_meta("last_channel_seq", "100") or "100") + 1
            self.set_meta("last_channel_seq", str(seq))
            raw_id = 9000000000 + seq
            chat_id = _normalize_channel_id(raw_id)
            self.upsert_chat(
                chat_id=chat_id,
                title=title,
                chat_type="group" if megagroup else "channel",
                is_group=megagroup,
                is_channel=True,
                broadcast=broadcast and not megagroup,
                creator=True,
            )
            return self.get_chat(chat_id) or {}

    def get_chat(self, ref: Any) -> Optional[dict[str, Any]]:
        """Resolve a chat row by numeric ID, username (with or without ``@``), or title."""
        with self._lock:
            if isinstance(ref, int) and not isinstance(ref, bool):
                row = self._conn.execute("SELECT * FROM chats WHERE chat_id = ?", (int(ref),)).fetchone()
                if row:
                    return dict(row)
                alt = _normalize_channel_id(int(ref))
                row = self._conn.execute("SELECT * FROM chats WHERE chat_id = ?", (alt,)).fetchone()
                return dict(row) if row else None
            if isinstance(ref, str):
                cleaned = ref.strip().lstrip("@")
                if not cleaned:
                    return None
                if cleaned.lstrip("-").isdigit():
                    return self.get_chat(int(cleaned))
                row = self._conn.execute(
                    "SELECT * FROM chats WHERE LOWER(username) = LOWER(?) OR title = ? LIMIT 1",
                    (cleaned, cleaned),
                ).fetchone()
                return dict(row) if row else None
            return None

    def list_chats(self, *, limit: Optional[int] = None, offset_date: Optional[float] = None) -> list[dict[str, Any]]:
        with self._lock:
            sql = "SELECT * FROM chats"
            params: list[Any] = []
            if offset_date is not None and offset_date > 0:
                sql += " WHERE updated_at < ?"
                params.append(float(offset_date))
            sql += " ORDER BY pinned DESC, updated_at DESC"
            if limit is not None and limit > 0:
                sql += " LIMIT ?"
                params.append(int(limit))
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def update_chat_field(self, chat_id: int, field: str, value: Any) -> None:
        if field not in ("ttl_period", "mute_until"):
            return
        with self._lock:
            self._conn.execute(f"UPDATE chats SET {field} = ? WHERE chat_id = ?", (int(value), int(chat_id)))
            self._conn.commit()

    def upsert_topic(self, chat_id: int, topic_id: int, title: str, icon_color: int = 0x6FB9F0) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO topics (chat_id, topic_id, title, icon_color, closed)
                VALUES (?, ?, ?, ?, 0)
                ON CONFLICT(chat_id, topic_id) DO UPDATE SET title = excluded.title, icon_color = excluded.icon_color
                """,
                (int(chat_id), int(topic_id), str(title), int(icon_color)),
            )
            self._conn.commit()

    def list_topics(self, chat_id: int, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM topics WHERE chat_id = ? ORDER BY topic_id ASC LIMIT ?",
                (int(chat_id), max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Invites ---

    def ensure_invite(self, chat_id: int, invite_hash: Optional[str] = None, link: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            if invite_hash is None:
                row = self._conn.execute(
                    "SELECT * FROM invites WHERE chat_id = ? AND revoked = 0 LIMIT 1",
                    (int(chat_id),),
                ).fetchone()
                if row:
                    return dict(row)
                invite_hash = "tdrive_inv_" + "".join(random.choices(string.ascii_letters + string.digits, k=16))
            resolved_link = link or f"https://t.me/+{invite_hash}"
            self._conn.execute(
                """
                INSERT INTO invites (chat_id, invite_hash, link, revoked)
                VALUES (?, ?, ?, 0)
                ON CONFLICT(invite_hash) DO UPDATE SET chat_id = excluded.chat_id, link = excluded.link, revoked = 0
                """,
                (int(chat_id), str(invite_hash), str(resolved_link)),
            )
            self._conn.commit()
            return {"chat_id": int(chat_id), "invite_hash": str(invite_hash), "link": str(resolved_link), "revoked": 0}

    def list_invites(self, chat_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM invites WHERE chat_id = ? AND revoked = 0",
                (int(chat_id),),
            ).fetchall()
            return [dict(r) for r in rows]

    def resolve_invite(self, invite_hash: str) -> Optional[dict[str, Any]]:
        clean = str(invite_hash or "").strip().lstrip("+")
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM invites WHERE invite_hash = ? AND revoked = 0",
                (clean,),
            ).fetchone()
            return self.get_chat(int(row["chat_id"])) if row else None

    # --- Worker Bots ---

    def ensure_worker_bots(self, target_count: int) -> list[dict[str, Any]]:
        count = max(0, min(5, int(target_count)))
        with self._lock:
            bots: list[dict[str, Any]] = []
            for idx in range(1, count + 1):
                bot_id = 7000000000 + idx
                username = f"tdrive_mock_worker_{idx}_bot"
                token = f"{bot_id}:mock_token_secret_{idx:02d}_tdrive_test_mode"
                self._conn.execute(
                    """
                    INSERT INTO bots (bot_id, username, token)
                    VALUES (?, ?, ?)
                    ON CONFLICT(bot_id) DO UPDATE SET username = excluded.username, token = excluded.token
                    """,
                    (bot_id, username, token),
                )
                bots.append({"bot_id": bot_id, "username": username, "token": token})
            self._conn.execute("DELETE FROM bots WHERE bot_id > ?", (7000000000 + count,))
            self._conn.commit()
            return bots

    def list_worker_bots(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute("SELECT * FROM bots ORDER BY bot_id ASC").fetchall()]

    # --- Messages ---

    def _next_msg_id_locked(self, chat_id: int) -> int:
        row = self._conn.execute("SELECT MAX(msg_id) AS m FROM messages WHERE chat_id = ?", (int(chat_id),)).fetchone()
        return int(row["m"] or 0) + 1

    def add_message(
        self,
        *,
        chat_id: int,
        sender_id: int,
        sender_is_bot: bool = False,
        text: str = "",
        payload_bytes: Optional[bytes] = None,
        thumb_bytes: Optional[bytes] = None,
        file_name: Optional[str] = None,
        mime_type: Optional[str] = None,
        media_type: Optional[str] = None,
        force_document: bool = False,
        duration_sec: float = 0.0,
        width: int = 0,
        height: int = 0,
        reply_to_msg_id: Optional[int] = None,
        topic_id: Optional[int] = None,
        noforwards: bool = False,
        date_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        """Insert a message row (and optional blob/thumbnail files) into ``store.db``."""
        cid = int(chat_id)
        ts = float(date_ts if date_ts is not None else time.time())
        with self._lock:
            msg_id = self._next_msg_id_locked(cid)
            blob_name: Optional[str] = None
            thumb_blob_name: Optional[str] = None
            resolved_name = file_name
            resolved_mime = mime_type
            resolved_media_type = media_type
            file_size = 0
            doc_id = None

            if payload_bytes is not None:
                file_size = len(payload_bytes)
                resolved_name = os.path.basename(file_name or f"file_{msg_id}.bin")
                resolved_mime = mime_type or mimetypes.guess_type(resolved_name)[0] or "application/octet-stream"
                resolved_media_type = media_type or _infer_media_type(
                    resolved_name, resolved_mime, force_document=force_document
                )
                blob_name = self.write_blob(f"{cid}_{msg_id}.bin", payload_bytes)
                doc_id = abs(cid) * 100000 + msg_id
                if thumb_bytes:
                    thumb_blob_name = self.write_blob(f"{cid}_{msg_id}.thumb.bin", thumb_bytes)

            self._conn.execute(
                """
                INSERT INTO messages (
                    chat_id, msg_id, sender_id, sender_is_bot, date_ts, text,
                    reply_to_msg_id, topic_id, media_type, file_name, mime_type,
                    file_size, duration_sec, width, height, doc_id, blob_name,
                    thumb_blob_name, noforwards
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    msg_id,
                    int(sender_id),
                    1 if sender_is_bot else 0,
                    ts,
                    str(text or ""),
                    int(reply_to_msg_id) if reply_to_msg_id is not None else None,
                    int(topic_id) if topic_id is not None else None,
                    resolved_media_type,
                    resolved_name,
                    resolved_mime,
                    int(file_size),
                    float(duration_sec or 0.0),
                    int(width or 0),
                    int(height or 0),
                    doc_id,
                    blob_name,
                    thumb_blob_name,
                    1 if noforwards else 0,
                ),
            )
            self._conn.execute("UPDATE chats SET updated_at = MAX(updated_at, ?) WHERE chat_id = ?", (ts, cid))
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?",
                (cid, msg_id),
            ).fetchone()
            return dict(row)

    def get_message_row(self, chat_id: int, msg_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?",
                (int(chat_id), int(msg_id)),
            ).fetchone()
            return dict(row) if row else None

    def get_last_message_row(self, chat_id: int) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? ORDER BY msg_id DESC LIMIT 1",
                (int(chat_id),),
            ).fetchone()
            return dict(row) if row else None

    def count_messages(self, chat_id: int) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM messages WHERE chat_id = ?", (int(chat_id),)).fetchone()
            return int(row["c"] or 0)

    def query_messages(
        self,
        chat_id: int,
        *,
        limit: Optional[int] = None,
        offset_id: int = 0,
        min_id: int = 0,
        max_id: int = 0,
        reverse: bool = False,
        search: Optional[str] = None,
        media_filter: Optional[str] = None,
        topic_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Query chat messages with Telethon-compatible pagination, search, topic, and media filters."""
        clauses = ["chat_id = ?"]
        params: list[Any] = [int(chat_id)]
        if offset_id and offset_id > 0:
            clauses.append("msg_id > ?" if reverse else "msg_id < ?")
            params.append(int(offset_id))
        if min_id and min_id > 0:
            clauses.append("msg_id > ?")
            params.append(int(min_id))
        if max_id and max_id > 0:
            clauses.append("msg_id < ?")
            params.append(int(max_id))
        if topic_id is not None:
            clauses.append("topic_id = ?")
            params.append(int(topic_id))
        if search:
            clauses.append("(LOWER(text) LIKE ? OR LOWER(COALESCE(file_name, '')) LIKE ?)")
            like = f"%{search.lower()}%"
            params.extend([like, like])
        if media_filter == "photo":
            clauses.append("media_type = 'photo'")
        elif media_filter == "video":
            clauses.append("media_type = 'video'")
        elif media_filter == "document":
            clauses.append("media_type = 'document'")
        elif media_filter == "music":
            clauses.append("media_type = 'audio'")
        elif media_filter == "voice":
            clauses.append("media_type = 'voice'")

        order = "ASC" if reverse else "DESC"
        sql = f"SELECT * FROM messages WHERE {' AND '.join(clauses)} ORDER BY msg_id {order}"
        if limit is not None and limit > 0:
            sql += " LIMIT ?"
            params.append(int(limit))
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def forward_messages(
        self,
        from_chat_id: int,
        to_chat_id: int,
        msg_ids: list[int],
        *,
        sender_id: int,
        sender_is_bot: bool = False,
    ) -> list[dict[str, Any]]:
        """Zero-copy forward messages by cloning metadata rows referencing the same blobs."""
        results: list[dict[str, Any]] = []
        now = time.time()
        with self._lock:
            for mid in msg_ids:
                src = self._conn.execute(
                    "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?",
                    (int(from_chat_id), int(mid)),
                ).fetchone()
                if src is None:
                    results.append({})
                    continue
                new_id = self._next_msg_id_locked(int(to_chat_id))
                self._conn.execute(
                    """
                    INSERT INTO messages (
                        chat_id, msg_id, sender_id, sender_is_bot, date_ts, text,
                        reply_to_msg_id, topic_id, media_type, file_name, mime_type,
                        file_size, duration_sec, width, height, doc_id, blob_name,
                        thumb_blob_name, noforwards
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(to_chat_id),
                        new_id,
                        int(sender_id),
                        1 if sender_is_bot else 0,
                        now,
                        src["text"],
                        src["media_type"],
                        src["file_name"],
                        src["mime_type"],
                        src["file_size"],
                        src["duration_sec"],
                        src["width"],
                        src["height"],
                        src["doc_id"],
                        src["blob_name"],
                        src["thumb_blob_name"],
                        0,
                    ),
                )
                self._conn.execute(
                    "UPDATE chats SET updated_at = MAX(updated_at, ?) WHERE chat_id = ?",
                    (now, int(to_chat_id)),
                )
                row = self._conn.execute(
                    "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?",
                    (int(to_chat_id), new_id),
                ).fetchone()
                results.append(dict(row))
            self._conn.commit()
        return results

    def delete_messages(self, chat_id: int, msg_ids: list[int]) -> int:
        """Delete messages and reclaim blob files once no remaining message references them."""
        clean_ids = [int(mid) for mid in msg_ids if isinstance(mid, int) and mid > 0]
        if not clean_ids:
            return 0
        candidates: set[str] = set()
        deleted = 0
        with self._lock:
            placeholders = ",".join("?" for _ in clean_ids)
            rows = self._conn.execute(
                f"SELECT blob_name, thumb_blob_name FROM messages WHERE chat_id = ? AND msg_id IN ({placeholders})",
                [int(chat_id), *clean_ids],
            ).fetchall()
            for r in rows:
                if r["blob_name"]:
                    candidates.add(str(r["blob_name"]))
                if r["thumb_blob_name"]:
                    candidates.add(str(r["thumb_blob_name"]))
            cur = self._conn.execute(
                f"DELETE FROM messages WHERE chat_id = ? AND msg_id IN ({placeholders})",
                [int(chat_id), *clean_ids],
            )
            deleted = int(cur.rowcount or 0)
            self._conn.commit()
            if candidates:
                self._cleanup_unreferenced_blobs(candidates)
        return deleted

    def avatar_marker(self, chat_row: dict[str, Any]) -> Any:
        """Return a non-empty photo marker object when a chat carries an avatar blob."""
        return _PHOTO_MARKER if chat_row.get("avatar_blob") else None
