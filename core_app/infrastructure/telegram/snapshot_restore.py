"""Telegram snapshot scanning, TDDB cache/delta reconstruction, binary/SQL restore, and WAL startup."""

import asyncio
from dataclasses import dataclass
import hashlib
import logging
import sqlite3
from typing import Any, Optional

from core_app.core import crypto_handler as cr
from core_app.infrastructure.telegram.snapshot_cache import (
    get_cache_file_size,
    read_cached_snapshot,
    write_cached_snapshot,
)
from core_app.infrastructure.telegram.snapshot_chain import (
    RestoreCandidate,
    ScannedMessage,
    extract_msg_date_ts,
    extract_msg_file_size,
)
from core_app.infrastructure.telegram.snapshot_codec import (
    SnapshotHeader,
    apply_delta_envelope,
    compute_page_hashes,
    decode_base_envelope,
    is_tddb_envelope,
)
from core_app.migrations import decode_legacy_snapshot_payload, decrypt_with_migrations


class _CloudDbDecryptError(ValueError):
    """Raised when a cloud DB payload cannot be decrypted with the active key."""


@dataclass(frozen=True)
class RestoreOutcome:
    """Structured result of restoring one candidate snapshot for atomic state commit."""

    succeeded: bool
    is_tddb: bool
    has_gap: bool
    header: Optional[SnapshotHeader]
    change_marker: Optional[tuple[int, int]]
    page_hashes: list[bytes]
    base_ref: tuple[int, int]
    prev_base_ref: Optional[tuple[int, int]]
    base_payload_bytes: int
    delta_refs: list[tuple[int, int, int]]
    latest_msg_id: int
    group_id: int
    password_required: bool = False


class SnapshotRestoreHelper:
    """Handles Telegram message discovery, TDDB reconstruction, DB restore, and startup WAL replay."""

    def __init__(self, manager: Any):
        self.manager = manager

    async def fetch_search_messages(
        self, client: Any, gid: int, *, limit: int, search: Optional[str] = None
    ) -> list[Any]:
        """Fetch recent or hashtag-searched messages from one group, tolerating mock doubles."""
        kwargs: dict[str, Any] = {"limit": limit}
        if search is not None:
            kwargs["search"] = search
        try:
            get_res = client.get_messages(gid, **kwargs)
            res = await get_res if (asyncio.iscoroutine(get_res) or hasattr(get_res, "__await__")) else get_res
            if isinstance(res, (list, tuple)):
                return [m for m in res if m is not None]
        except Exception as exc:
            self.manager._logger.debug(
                "%s get_messages(search=%s) failed for group %s: %s",
                self.manager.DB_LABEL,
                search,
                gid,
                exc,
            )
        return []

    async def scan_group_messages(
        self,
        client: Any,
        gid: int,
        *,
        iter_limit: int = 50,
        base_limit: int = 10,
        delta_limit: int = 40,
    ) -> list[ScannedMessage]:
        """Collect caption-tagged snapshot/delta messages via iter_messages union hashtag search."""
        base_tag = self.manager.SNAPSHOT_TAG
        delta_tag = self.manager._resolve_delta_tag()
        raw_msgs: list[Any] = []

        if iter_limit > 0 and hasattr(client, "iter_messages"):
            try:
                iter_res = client.iter_messages(gid, limit=iter_limit)
                if asyncio.iscoroutine(iter_res):
                    iter_res.close()
                elif hasattr(iter_res, "__aiter__"):
                    async for message in iter_res:
                        if message is not None:
                            raw_msgs.append(message)
                elif isinstance(iter_res, (list, tuple)):
                    raw_msgs.extend(m for m in iter_res if m is not None)
            except Exception as exc:
                self.manager._logger.debug("%s iter_messages failed for group %s: %s", self.manager.DB_LABEL, gid, exc)

        if base_limit > 0 and base_tag:
            raw_msgs.extend(await self.fetch_search_messages(client, gid, limit=base_limit, search=base_tag))
        if delta_limit > 0 and delta_tag:
            raw_msgs.extend(await self.fetch_search_messages(client, gid, limit=delta_limit, search=delta_tag))

        deduped: dict[int, ScannedMessage] = {}
        for msg in raw_msgs:
            msg_id = getattr(msg, "id", None)
            text = getattr(msg, "text", None)
            if not isinstance(msg_id, int) or not text:
                continue
            text_str = str(text)
            if (base_tag and base_tag in text_str) or (delta_tag and delta_tag in text_str):
                deduped[msg_id] = ScannedMessage(
                    group_id=int(gid),
                    msg_id=msg_id,
                    date_ts=extract_msg_date_ts(msg),
                    text=text_str,
                    raw_msg=msg,
                )
        return list(deduped.values())

    @staticmethod
    async def download_msg_bytes(msg: Any) -> Optional[bytes]:
        """Download Telegram media payload into memory bytes."""
        dl_res = msg.download_media(file=bytes) if hasattr(msg, "download_media") else None
        if dl_res is None:
            return None
        data = await dl_res if (asyncio.iscoroutine(dl_res) or hasattr(dl_res, "__await__")) else dl_res
        return bytes(data) if data else None

    @staticmethod
    def _estimate_base_size(candidate: RestoreCandidate, cache_scope: str, api_id: Optional[int]) -> int:
        """Estimate base payload size without downloading via Telegram metadata or local cache size."""
        size = extract_msg_file_size(candidate.base_msg.raw_msg)
        if size > 0:
            return size
        if cache_scope and api_id:
            return get_cache_file_size(cache_scope, int(api_id))
        return 0

    @staticmethod
    def _build_metadata_delta_refs(deltas: tuple[ScannedMessage, ...]) -> list[tuple[int, int, int]]:
        return [(d.group_id, d.msg_id, extract_msg_file_size(d.raw_msg)) for d in deltas]

    async def reconstruct_tddb_candidate(
        self,
        candidate: RestoreCandidate,
        api_id: Optional[int],
        key: bytes,
        *,
        custom_password: Optional[str] = None,
    ) -> tuple[SnapshotHeader, bytes, list[tuple[int, int, int]], int]:
        """Reconstruct a TDDB candidate using local cache fast-paths with safe full fallback."""
        target_seq = len(candidate.deltas)
        cache_scope = self.manager.CACHE_SCOPE
        cached = (
            await asyncio.to_thread(read_cached_snapshot, cache_scope, int(api_id))
            if (cache_scope and api_id)
            else None
        )

        # Fast-path 1: exact local cache hit (zero network downloads), preserving delta refs & base size.
        if cached is not None and cached[0].epoch_id == candidate.epoch_id and cached[0].seq == target_seq:
            self.manager._logger.info(
                "%s restored from local encrypted cache (seq=%d).", self.manager.DB_LABEL, target_seq
            )
            delta_refs = self._build_metadata_delta_refs(candidate.deltas)
            base_size = self._estimate_base_size(candidate, cache_scope, api_id)
            return cached[0], cached[1], delta_refs, base_size

        # Fast-path 2: local cache lags behind -> fetch only missing deltas; fall back to full rebuild on error.
        if cached is not None and cached[0].epoch_id == candidate.epoch_id and 0 <= cached[0].seq < target_seq:
            try:
                header, raw_bytes = cached
                start_idx = cached[0].seq
                delta_refs = self._build_metadata_delta_refs(candidate.deltas[:start_idx])
                base_size = self._estimate_base_size(candidate, cache_scope, api_id)
                for d_msg in candidate.deltas[start_idx:]:
                    enc = await self.download_msg_bytes(d_msg.raw_msg)
                    if not enc:
                        raise ValueError(f"Empty delta download for msg {d_msg.msg_id}")
                    delta_refs.append((d_msg.group_id, d_msg.msg_id, len(enc)))
                    header, raw_bytes = await asyncio.to_thread(
                        self._apply_one_delta,
                        enc,
                        raw_bytes,
                        key,
                        str(api_id),
                        candidate.epoch_id,
                        header.seq + 1,
                        custom_password=custom_password,
                    )
                if cache_scope and api_id:
                    await asyncio.to_thread(
                        write_cached_snapshot,
                        cache_scope,
                        int(api_id),
                        header.epoch_id,
                        header.seq,
                        raw_bytes,
                        page_size=header.page_size,
                    )
                return header, raw_bytes, delta_refs, base_size
            except Exception as exc:
                self.manager._logger.warning(
                    "%s cache delta catch-up failed for epoch %s; falling back to full cloud rebuild: %s",
                    self.manager.DB_LABEL,
                    f"{candidate.epoch_id:016x}" if candidate.epoch_id else "none",
                    exc,
                )

        # Full fallback: download base + all contiguous deltas and verify authenticated header epoch.
        base_enc = await self.download_msg_bytes(candidate.base_msg.raw_msg)
        if not base_enc:
            raise ValueError(f"Empty base snapshot download for msg {candidate.base_msg.msg_id}")
        base_size = len(base_enc)
        header, raw_bytes = await asyncio.to_thread(
            self._decode_cloud_base,
            base_enc,
            key,
            str(api_id),
            candidate.epoch_id,
            custom_password=custom_password,
        )
        delta_refs = []
        for d_msg in candidate.deltas:
            delta_enc = await self.download_msg_bytes(d_msg.raw_msg)
            if not delta_enc:
                raise ValueError(f"Empty delta download for msg {d_msg.msg_id}")
            delta_refs.append((d_msg.group_id, d_msg.msg_id, len(delta_enc)))
            header, raw_bytes = await asyncio.to_thread(
                self._apply_one_delta,
                delta_enc,
                raw_bytes,
                key,
                str(api_id),
                candidate.epoch_id,
                header.seq + 1,
                custom_password=custom_password,
            )
        if cache_scope and api_id:
            await asyncio.to_thread(
                write_cached_snapshot,
                cache_scope,
                int(api_id),
                header.epoch_id,
                header.seq,
                raw_bytes,
                page_size=header.page_size,
            )
        return header, raw_bytes, delta_refs, base_size

    @staticmethod
    def _decrypt_cloud_blob(
        enc: bytes, key: bytes, api_id_str: str, custom_password: Optional[str] = None
    ) -> bytes:
        """Decrypt a cloud DB payload; custom-password mode skips legacy api_id-only compat providers."""
        try:
            if custom_password:
                return cr.decrypt(enc, key)
            return decrypt_with_migrations(enc, key, "cloud_db", api_id_str)
        except ValueError as exc:
            raise _CloudDbDecryptError(str(exc)) from exc

    @staticmethod
    def _decode_cloud_base(
        base_enc: bytes,
        key: bytes,
        api_id_str: str,
        expected_epoch_id: Optional[int],
        *,
        custom_password: Optional[str] = None,
    ) -> tuple[SnapshotHeader, bytes]:
        header, raw_bytes = decode_base_envelope(
            SnapshotRestoreHelper._decrypt_cloud_blob(base_enc, key, api_id_str, custom_password),
            require_seq_zero=True,
        )
        if expected_epoch_id is not None and header.epoch_id != expected_epoch_id:
            raise ValueError(
                f"TDDB BASE epoch mismatch: caption expected {expected_epoch_id}, header has {header.epoch_id}."
            )
        return header, raw_bytes

    @staticmethod
    def _apply_one_delta(
        enc: bytes,
        raw_bytes: bytes,
        key: bytes,
        api_id_str: str,
        expected_epoch_id: Optional[int],
        expected_seq: int,
        *,
        custom_password: Optional[str] = None,
    ) -> tuple[SnapshotHeader, bytes]:
        return apply_delta_envelope(
            raw_bytes,
            SnapshotRestoreHelper._decrypt_cloud_blob(enc, key, api_id_str, custom_password),
            expected_epoch_id=expected_epoch_id,
            expected_seq=expected_seq,
        )

    def apply_binary_to_live_conn(
        self,
        conn: sqlite3.Connection,
        raw_bytes: bytes,
        *,
        tddb_header: Optional[SnapshotHeader],
    ) -> tuple[Optional[tuple[int, int]], list[bytes]]:
        """Backup deserialized SQLite image into live conn and compute post-restore change marker."""
        temp_conn = sqlite3.connect(":memory:")
        change_marker: Optional[tuple[int, int]] = None
        try:
            temp_conn.deserialize(raw_bytes)
            with self.manager.db._db_lock:
                conn.execute("PRAGMA foreign_keys = OFF")
                try:
                    temp_conn.backup(conn)
                    pre_main_sha = (
                        hashlib.sha256(conn.serialize(name="main")).digest() if tddb_header is not None else None
                    )
                    self.manager._post_binary_restore_locked(conn)
                    # Capture change_marker AFTER rebuild_search_index() only if main bytes stayed identical.
                    if pre_main_sha is not None:
                        post_main_sha = hashlib.sha256(conn.serialize(name="main")).digest()
                        if post_main_sha == pre_main_sha:
                            change_marker = self.manager._read_change_marker(conn)
                finally:
                    conn.execute("PRAGMA foreign_keys = ON")
        finally:
            temp_conn.close()
        hashes = compute_page_hashes(raw_bytes, tddb_header.page_size) if tddb_header is not None else []
        return change_marker, hashes

    @staticmethod
    def _password_required_outcome(
        candidate: RestoreCandidate,
        base_ref: tuple[int, int],
        prev_ref: Optional[tuple[int, int]],
    ) -> RestoreOutcome:
        """Build a non-mutating RestoreOutcome signalling that a custom password is required."""
        return RestoreOutcome(
            succeeded=False,
            is_tddb=not candidate.is_legacy,
            has_gap=candidate.has_gap,
            header=None,
            change_marker=None,
            page_hashes=[],
            base_ref=base_ref,
            prev_base_ref=prev_ref,
            base_payload_bytes=0,
            delta_refs=[],
            latest_msg_id=candidate.latest_msg_id,
            group_id=candidate.group_id,
            password_required=True,
        )

    async def restore_from_candidate(
        self,
        candidate: RestoreCandidate,
        api_id: Optional[int],
        conn: sqlite3.Connection,
        plan_prev_base_ref: Optional[tuple[int, int]],
    ) -> Optional[RestoreOutcome]:
        """Attempt restoring one candidate snapshot and return a structured RestoreOutcome."""
        base_ref = (candidate.base_msg.group_id, candidate.base_msg.msg_id)
        prev_ref = plan_prev_base_ref if plan_prev_base_ref != base_ref else None
        custom_password = getattr(self.manager.shared_state, "db_encryption_password", None)
        if candidate.password_protected and not custom_password:
            self.manager._logger.info(
                "%s candidate (group=%s, base_msg=%s, epoch=%s) requires a custom encryption password.",
                self.manager.DB_LABEL,
                candidate.group_id,
                candidate.base_msg.msg_id,
                candidate.epoch_id,
            )
            return self._password_required_outcome(candidate, base_ref, prev_ref)
        try:
            key = cr.generate_cloud_db_key(str(api_id), custom_password)
            if not candidate.is_legacy and candidate.epoch_id is not None:
                header, raw_bytes, delta_refs, base_size = await self.reconstruct_tddb_candidate(
                    candidate, api_id, key, custom_password=custom_password
                )
                change_marker, page_hashes = await asyncio.to_thread(
                    self.apply_binary_to_live_conn, conn, raw_bytes, tddb_header=header
                )
                # Preserve all delta refs (including post-gap orphans) so next Base compaction cleans them.
                final_delta_refs = list(candidate.all_delta_refs) if candidate.has_gap else delta_refs
                return RestoreOutcome(
                    succeeded=True,
                    is_tddb=True,
                    has_gap=candidate.has_gap,
                    header=header,
                    change_marker=change_marker,
                    page_hashes=page_hashes,
                    base_ref=base_ref,
                    prev_base_ref=prev_ref,
                    base_payload_bytes=base_size,
                    delta_refs=final_delta_refs,
                    latest_msg_id=candidate.latest_msg_id,
                    group_id=candidate.group_id,
                )

            enc = await self.download_msg_bytes(candidate.base_msg.raw_msg)
            if not enc:
                return None

            def _decode_any():
                decrypted = self._decrypt_cloud_blob(enc, key, str(api_id), custom_password)
                if is_tddb_envelope(decrypted):
                    hdr, raw = decode_base_envelope(decrypted, require_seq_zero=True)
                    return ("tddb", hdr, raw)
                kind, payload = decode_legacy_snapshot_payload(decrypted)
                return (kind, None, payload)

            decoded_kind, maybe_header, payload = await asyncio.to_thread(_decode_any)
            if decoded_kind == "tddb" and maybe_header is not None and isinstance(payload, bytes):
                change_marker, page_hashes = await asyncio.to_thread(
                    self.apply_binary_to_live_conn, conn, payload, tddb_header=maybe_header
                )
                return RestoreOutcome(
                    succeeded=True,
                    is_tddb=True,
                    has_gap=False,
                    header=maybe_header,
                    change_marker=change_marker,
                    page_hashes=page_hashes,
                    base_ref=base_ref,
                    prev_base_ref=prev_ref,
                    base_payload_bytes=len(enc),
                    delta_refs=[],
                    latest_msg_id=candidate.base_msg.msg_id,
                    group_id=candidate.group_id,
                )
            if decoded_kind == "sqlite_binary" and isinstance(payload, bytes):
                await asyncio.to_thread(self.apply_binary_to_live_conn, conn, payload, tddb_header=None)
            else:
                await asyncio.to_thread(self.apply_snapshot_sql, conn, str(payload))
            return RestoreOutcome(
                succeeded=True,
                is_tddb=False,
                has_gap=False,
                header=None,
                change_marker=None,
                page_hashes=[],
                base_ref=base_ref,
                prev_base_ref=prev_ref,
                base_payload_bytes=0,
                delta_refs=[],
                latest_msg_id=candidate.base_msg.msg_id,
                group_id=candidate.group_id,
            )
        except _CloudDbDecryptError as exc:
            if candidate.password_protected:
                self.manager._logger.warning(
                    "Failed to decrypt password-protected %s candidate (group=%s, base_msg=%s, epoch=%s): %s",
                    self.manager.DB_LABEL,
                    candidate.group_id,
                    candidate.base_msg.msg_id,
                    candidate.epoch_id,
                    exc,
                )
                return self._password_required_outcome(candidate, base_ref, prev_ref)
            self.manager._logger.warning(
                "Failed restoring %s candidate (group=%s, base_msg=%s, epoch=%s): %s",
                self.manager.DB_LABEL,
                candidate.group_id,
                candidate.base_msg.msg_id,
                candidate.epoch_id,
                exc,
            )
            return None
        except Exception as exc:
            self.manager._logger.warning(
                "Failed restoring %s candidate (group=%s, base_msg=%s, epoch=%s): %s",
                self.manager.DB_LABEL,
                candidate.group_id,
                candidate.base_msg.msg_id,
                candidate.epoch_id,
                exc,
            )
            return None

    def apply_snapshot_sql(self, conn: sqlite3.Connection, sql_dump: str) -> None:
        """Reset schema and replay allowed INSERT statements from a legacy decrypted SQL dump."""
        allowed_tables = self.manager.ALLOWED_TABLES
        with self.manager.db._db_lock:
            try:
                conn.execute("PRAGMA foreign_keys = OFF")
                self.manager._drop_objects_before_sql_restore(conn)
                self.manager.db._create_tables()

                statements: list[str] = []
                current_stmt: list[str] = []
                for line in sql_dump.replace("\r\n", "\n").split("\n"):
                    if not line.strip() and not current_stmt:
                        continue
                    current_stmt.append(line)
                    stmt_str = "\n".join(current_stmt)
                    if sqlite3.complete_statement(stmt_str):
                        statements.append(stmt_str)
                        current_stmt = []

                for statement in statements:
                    stmt = statement.strip()
                    if stmt.upper().startswith("INSERT INTO"):
                        try:
                            parts = stmt.split()
                            if len(parts) > 2:
                                table_name = parts[2].split("(")[0].strip('"').strip("'").lower()
                                if table_name in allowed_tables:
                                    self.manager._execute_snapshot_insert(conn, table_name, stmt)
                        except Exception as exc:
                            self.manager._logger.warning(
                                "Skipping problematic %s INSERT: %s", self.manager.DB_LABEL, exc
                            )

                self.manager._post_sql_restore_locked(conn)
                self.manager._logger.info("%s successfully restored from snapshot.", self.manager.DB_LABEL)
            except Exception as exc:
                self.manager._logger.error(
                    "%s SQL execution failed during restoration: %s", self.manager.DB_LABEL, exc, exc_info=True
                )
                self.manager.db._init_db()
                if self.manager._RERAISE_SQL_RESTORE_ERROR:
                    raise
            finally:
                try:
                    conn.execute("PRAGMA foreign_keys = ON")
                except sqlite3.Error:
                    pass

    def handle_startup_wal(self, conn: sqlite3.Connection) -> None:
        """Quarantine conflicted WAL logs from prior conflict sessions, otherwise replay pending WAL."""
        tl = getattr(self.manager.db, "transaction_logger", None)
        if tl is not None and callable(getattr(tl, "has_conflict_marker", None)) and tl.has_conflict_marker():
            tl.quarantine_conflict_logs()
            self.manager._log_health_event(logging.WARNING, "db_conflict_wal_quarantined")
            return
        self.replay_pending_transactions(conn)

    def replay_pending_transactions(self, conn: sqlite3.Connection) -> None:
        """Replay pending WAL operations, quarantine corrupt logs, and flag SyncManager if replayed."""
        if not hasattr(self.manager.db, "transaction_logger"):
            return
        txn_logger = self.manager.db.transaction_logger
        try:
            with self.manager.db._db_lock:
                txn_logger.replay(conn)
            if getattr(txn_logger, "last_replay_count", 0) > 0 and getattr(self.manager.db, "sync_manager", None):
                self.manager.db.sync_manager.add_change(1)
            if getattr(txn_logger, "last_replay_had_corruption", False) and hasattr(
                txn_logger, "quarantine_corrupt_logs"
            ):
                txn_logger.quarantine_corrupt_logs()
        except Exception as exc:
            self.manager._logger.error("%s transaction log replay failed: %s", self.manager.DB_LABEL, exc)
            if "malformed" in str(exc) or "corrupt" in str(exc):
                if hasattr(txn_logger, "quarantine_corrupt_logs"):
                    txn_logger.quarantine_corrupt_logs()
                else:
                    txn_logger.clear()
