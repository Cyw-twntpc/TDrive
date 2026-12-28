"""Unit tests for TDDB v1 incremental snapshot sync, conflict guard, WAL quarantine, and GC."""

import asyncio
from datetime import datetime, timezone
import gzip
import hashlib
import sqlite3
from unittest.mock import AsyncMock, MagicMock

import pytest

from core_app.core import crypto_handler as cr
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.infrastructure.telegram.snapshot_codec import (
    KIND_BASE,
    KIND_DELTA,
    apply_delta_envelope,
    decode_base_envelope,
    format_snapshot_caption,
    parse_snapshot_caption,
)


class _FakeTelegramStore:
    """In-memory Telegram storage group double supporting send_file, delete_messages, and search."""

    def __init__(self):
        self._next_id = 100
        self.messages: dict[int, list[MagicMock]] = {}
        self.deleted: list[tuple[int, list[int]]] = []
        self.fail_next_send = False

    def _make_msg(self, gid: int, msg_id: int, text: str, payload: bytes, ts: float):
        msg = MagicMock()
        msg.id = msg_id
        msg.text = text
        msg.date = datetime.fromtimestamp(ts, tz=timezone.utc)
        msg.download_media = AsyncMock(return_value=payload)
        return msg

    async def send_file(self, gid: int, file=None, caption: str = ""):
        if self.fail_next_send:
            self.fail_next_send = False
            raise RuntimeError("simulated upload failure")
        payload = file.read() if hasattr(file, "read") else bytes(file)
        mid = self._next_id
        self._next_id += 1
        msg = self._make_msg(gid, mid, caption, payload, float(mid))
        self.messages.setdefault(gid, []).append(msg)
        return msg

    async def delete_messages(self, gid: int, ids: list[int]):
        self.deleted.append((gid, list(ids)))
        id_set = set(ids)
        self.messages[gid] = [m for m in self.messages.get(gid, []) if m.id not in id_set]

    async def get_messages(self, gid: int, limit: int = 10, search: str | None = None):
        msgs = list(reversed(self.messages.get(gid, [])))
        if search:
            msgs = [m for m in msgs if search in (m.text or "")]
        return msgs[:limit]

    def iter_messages(self, gid: int, limit: int = 50):
        async def _gen():
            for m in list(reversed(self.messages.get(gid, [])))[:limit]:
                yield m

        return _gen()

    def build_client(self) -> MagicMock:
        client = MagicMock()
        client.is_connected = MagicMock(return_value=True)
        client.send_file = AsyncMock(side_effect=self.send_file)
        client.delete_messages = AsyncMock(side_effect=self.delete_messages)
        client.get_messages = AsyncMock(side_effect=self.get_messages)
        client.iter_messages = MagicMock(side_effect=self.iter_messages)
        return client


class TestIncrementalSnapshotLifecycle:
    @pytest.mark.asyncio
    async def test_30_small_writes_compact_at_25_and_preserve_cold_backup(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        state.group_id = -1001
        state.is_logged_in = True
        mgr = MetadataManager(db, state)
        folder_repo = FolderRepository(db)
        store = _FakeTelegramStore()
        client = store.build_client()

        captions: list[str] = []
        orig_send = store.send_file

        async def _tracking_send(gid, file=None, caption=""):
            captions.append(caption)
            return await orig_send(gid, file=file, caption=caption)

        client.send_file = AsyncMock(side_effect=_tracking_send)

        # First sync publishes BASE (seq=0), next 25 small writes publish DELTAs (1..25),
        # 26th write compacts to a new BASE, and remaining 3 writes publish DELTAs.
        for i in range(30):
            folder_repo.add_folder(1, f"Dir_{i:02d}")
            assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True

        parsed = [parse_snapshot_caption(c, base_tag=mgr.SNAPSHOT_TAG, delta_tag=mgr.DELTA_TAG) for c in captions]
        bases = [p for p in parsed if p is not None and p.kind == KIND_BASE]
        deltas = [p for p in parsed if p is not None and p.kind == KIND_DELTA]
        assert len(bases) == 2
        assert len(deltas) == 28
        # Old deltas from epoch 1 must be deleted; epoch 1 base remains as cold backup.
        all_deleted = {mid for _gid, ids in store.deleted for mid in ids}
        assert 100 not in all_deleted  # First base retained as cold backup
        assert 101 in all_deleted  # Old delta deleted
        assert mgr._prev_base_msg_ref == (-1001, 100)

    @pytest.mark.asyncio
    async def test_failed_base_upload_preserves_old_messages_and_wal(self, in_memory_db, tmp_path):
        db = in_memory_db.main_db
        db.transaction_logger = TransactionLogger(str(tmp_path / "wal.bin"))
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        first_base_id = mgr._last_snapshot_msg_id

        FolderRepository(db).add_folder(1, "KeepInWal")
        store.fail_next_send = True
        assert await mgr.sync_db_to_cloud(client, -1001, 123456, force_base=True) is False
        assert store.deleted == []
        assert mgr._last_snapshot_msg_id == first_base_id
        assert db.transaction_logger.has_pending_ops() is True

    @pytest.mark.asyncio
    async def test_o1_noop_skip_avoids_backup_and_upload(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        assert client.send_file.await_count == 1

        # Second call with no mutations must skip backup, serialize, and send_file.
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        assert client.send_file.await_count == 1

        # force_base=True overrides no-op skip.
        assert await mgr.sync_db_to_cloud(client, -1001, 123456, force_base=True) is True
        assert client.send_file.await_count == 2

    @pytest.mark.asyncio
    async def test_vacuum_skipped_safely_during_batch_write(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        # Simulate FORCE_SYNC_SCORE firing while _batch_depth > 0 without holding RLock across await
        conn = db._get_conn()
        conn.execute("CREATE TABLE _pad (x BLOB)")
        conn.executemany("INSERT INTO _pad VALUES (?)", [(b"a" * 2048,) for _ in range(16)])
        conn.execute("DELETE FROM _pad")
        conn.commit()
        db._batch_depth = 1
        try:
            ok = await mgr.sync_db_to_cloud(client, -1001, 123456, force_base=True)
            assert ok is True
        finally:
            db._batch_depth = 0

    @pytest.mark.asyncio
    async def test_reconstructed_raw_bytes_baseline_preserves_chain_after_post_restore_mutation(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        state.group_id = -1001
        state.group_id_map = {1: -1001}
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        FolderRepository(db).add_folder(1, "Origin")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True

        # Simulate restart + post-restore mutation (e.g., AuthService updating storage_groups)
        mgr.reset_state()
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=123456) is True
        conn = db._get_conn()
        conn.execute(
            "INSERT OR REPLACE INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) "
            "VALUES (1, -1001, 'Updated', '2026-12-28', 42, 1)"
        )
        conn.commit()
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True

        # Verify cloud BASE + DELTA strictly chain via prev_sha256 == target_sha256
        key = cr.generate_key_from_api_id("123456")
        msgs = store.messages[-1001]
        assert len(msgs) == 2
        base_env = cr.decrypt(await msgs[0].download_media(file=bytes), key)
        delta_env = cr.decrypt(await msgs[1].download_media(file=bytes), key)
        base_hdr, base_raw = decode_base_envelope(base_env)
        delta_hdr, rebuilt_raw = apply_delta_envelope(
            base_raw, delta_env, expected_epoch_id=base_hdr.epoch_id, expected_seq=1
        )
        assert delta_hdr.prev_sha256 == hashlib.sha256(base_raw).digest()
        assert hashlib.sha256(rebuilt_raw).digest() == delta_hdr.target_sha256

    @pytest.mark.asyncio
    async def test_legacy_v290_sqlite_snapshot_upgrades_and_strips_main_fts5(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        # Build a legacy v2.9.0 raw gzip SQLite snapshot containing main.search_index
        legacy_conn = sqlite3.connect(":memory:")
        legacy_conn.execute(
            "CREATE TABLE folders (id INTEGER PRIMARY KEY AUTOINCREMENT, parent_id INTEGER, name TEXT NOT NULL, total_size REAL DEFAULT 0, modif_date REAL, thumbs_db_msg_id INTEGER, thumbs_db_hash TEXT, folder_type TEXT DEFAULT 'normal', icon_data TEXT DEFAULT NULL)"
        )
        legacy_conn.execute("INSERT INTO folders (id, parent_id, name) VALUES (1, NULL, 'TDrive')")
        legacy_conn.execute("INSERT INTO folders (id, parent_id, name) VALUES (2, 1, 'LegacyFolder')")
        legacy_conn.execute(
            "CREATE VIRTUAL TABLE search_index USING fts5(name, item_type UNINDEXED, item_id UNINDEXED, folder_id UNINDEXED)"
        )
        legacy_raw = legacy_conn.serialize(name="main")
        legacy_conn.close()

        key = cr.generate_key_from_api_id("123456")
        legacy_enc = cr.encrypt(gzip.compress(legacy_raw), key)
        await store.send_file(-1001, file=legacy_enc, caption="#tdrive_db_snapshot")

        assert await mgr.initialize_db(client, group_id=[-1001], api_id=123456) is True
        has_main_fts = (
            db._get_conn().execute("SELECT COUNT(*) FROM main.sqlite_master WHERE name = 'search_index'").fetchone()[0]
        )
        assert has_main_fts == 0
        assert mgr._current_epoch_id is None

        # Next write automatically upgrades to TDDB v1 BASE
        FolderRepository(db).add_folder(1, "AfterUpgrade")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        assert mgr._current_epoch_id is not None

    @pytest.mark.asyncio
    async def test_corrupt_latest_epoch_falls_back_to_cold_backup_base(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        FolderRepository(db).add_folder(1, "SafeColdBackup")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        FolderRepository(db).add_folder(1, "NewEpochData")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456, force_base=True) is True

        # Corrupt the latest BASE message payload and clear local cache so restore must downgrade to cold backup
        from core_app.infrastructure.telegram.snapshot_cache import clear_snapshot_cache

        clear_snapshot_cache()
        store.messages[-1001][-1].download_media = AsyncMock(return_value=b"corrupt-bytes")
        mgr.reset_state()
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=123456) is True
        names = [r[0] for r in db._get_conn().execute("SELECT name FROM folders").fetchall()]
        assert "SafeColdBackup" in names
        assert "NewEpochData" not in names

    @pytest.mark.asyncio
    async def test_remote_conflict_aborts_push_and_quarantines_wal_on_restart(self, in_memory_db, tmp_path):
        db = in_memory_db.main_db
        wal_path = tmp_path / "pending_ops.bin"
        db.transaction_logger = TransactionLogger(str(wal_path))
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        state.group_id = -1001
        state.is_logged_in = True
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()
        state.client = client

        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True

        # Simulate another PC uploading a newer epoch at msg_id > local last_known
        other_caption = format_snapshot_caption(mgr.SNAPSHOT_TAG, kind=KIND_BASE, epoch_id=0xDEADBEEF, seq=0)
        await store.send_file(-1001, file=b"remote-base", caption=other_caption)

        FolderRepository(db).add_folder(1, "ConflictingLocalEdit")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is False
        assert mgr._remote_conflict_detected is True
        assert db.transaction_logger.has_conflict_marker() is True
        # Background trigger must return None so SyncManager stops retry storms
        assert await mgr._trigger_background_sync() is None

        # Simulate restart: initialize_db quarantines conflict WAL instead of replaying colliding PKs
        await store.send_file(
            -1001,
            file=store.messages[-1001][0].download_media.return_value,
            caption=store.messages[-1001][0].text,
        )
        # Drop the unparseable dummy remote msg so the valid snapshot restores
        store.messages[-1001] = [m for m in store.messages[-1001] if "deadbeef" not in m.text]
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=123456) is True
        assert not db.transaction_logger.has_conflict_marker()
        assert any(".conflict." in p.name for p in tmp_path.iterdir())
        names = [r[0] for r in db._get_conn().execute("SELECT name FROM folders").fetchall()]
        assert "ConflictingLocalEdit" not in names

    @pytest.mark.asyncio
    async def test_health_idle_compaction_triggers_at_15_deltas(self, in_memory_db):
        from core_app.application.health.maintenance_service import HealthMaintenanceService

        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        state.group_id = -1001
        state.is_logged_in = True
        mgr = MetadataManager(db, state)
        state.metadata_manager = mgr
        store = _FakeTelegramStore()
        client = store.build_client()
        state.client = client

        for i in range(16):
            FolderRepository(db).add_folder(1, f"IdleDir_{i:02d}")
            assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        assert mgr.needs_idle_compaction() is True

        health_svc = HealthMaintenanceService(
            shared_state=state,
            main_db=db,
            preview_cache=None,
            transfer_db=None,
            tg_history_cache=None,
            pack_publisher=None,
            metadata_manager=mgr,
            stream_buffer=None,
            video_player=None,
        )
        compacted = await health_svc._run_db_compaction_check()
        assert compacted == 1
        assert mgr._current_seq == 0
        assert mgr.needs_idle_compaction() is False

    @pytest.mark.asyncio
    async def test_mid_chain_gap_forces_new_epoch_and_cleans_orphan_deltas(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        for i in range(4):
            FolderRepository(db).add_folder(1, f"GapDir_{i}")
            assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True

        old_epoch = mgr._current_epoch_id
        # Remove seq=2 (msg index 2) to create a gap: base(100), seq=1(101), [missing 102], seq=3(103)
        store.messages[-1001] = [m for m in store.messages[-1001] if m.id != 102]

        from core_app.infrastructure.telegram.snapshot_cache import clear_snapshot_cache

        clear_snapshot_cache()
        mgr.reset_state()
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=123456) is True
        # Must NOT reuse the broken epoch_id
        assert mgr._current_epoch_id is None

        # Next write publishes a brand-new BASE epoch and cleans up both pre-gap (101) and post-gap (103) deltas
        FolderRepository(db).add_folder(1, "AfterGapRecovery")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        assert mgr._current_epoch_id is not None
        assert mgr._current_epoch_id != old_epoch
        deleted_ids = {mid for _g, ids in store.deleted for mid in ids}
        assert {101, 103}.issubset(deleted_ids)

    @pytest.mark.asyncio
    async def test_clutter_cleanup_never_deletes_newer_concurrent_snapshot(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        # Pre-seed an older orphan (id=50) and inject a newer concurrent message (id=999) returned by search
        older_orphan = store._make_msg(-1001, 50, "#tdrive_db_snapshot", b"old", 50.0)
        newer_concurrent = store._make_msg(
            -1001, 999, format_snapshot_caption(mgr.SNAPSHOT_TAG, kind=KIND_BASE, epoch_id=0xCAFE, seq=0), b"new", 999.0
        )
        store.messages[-1001] = [older_orphan]

        orig_get_messages = store.get_messages

        async def _get_with_race(gid, limit=10, search=None):
            res = await orig_get_messages(gid, limit=limit, search=search)
            if search == mgr.SNAPSHOT_TAG:
                return [newer_concurrent] + res
            return res

        client.get_messages = AsyncMock(side_effect=_get_with_race)
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        deleted_ids = {mid for _g, ids in store.deleted for mid in ids}
        assert 50 in deleted_ids
        assert 999 not in deleted_ids

    @pytest.mark.asyncio
    async def test_full_fallback_rejects_caption_vs_header_epoch_mismatch(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        FolderRepository(db).add_folder(1, "GoodColdBase")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        FolderRepository(db).add_folder(1, "TamperedCaptionBase")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456, force_base=True) is True

        # Tamper latest message caption epoch_id so it disagrees with the authenticated 96-byte header
        store.messages[-1001][-1].text = format_snapshot_caption(
            mgr.SNAPSHOT_TAG, kind=KIND_BASE, epoch_id=0x1111222233334444, seq=0
        )
        from core_app.infrastructure.telegram.snapshot_cache import clear_snapshot_cache

        clear_snapshot_cache()
        mgr.reset_state()
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=123456) is True
        names = [r[0] for r in db._get_conn().execute("SELECT name FROM folders").fetchall()]
        assert "GoodColdBase" in names
        assert "TamperedCaptionBase" not in names

    @pytest.mark.asyncio
    async def test_o1_noop_skip_succeeds_immediately_after_restore_and_fts_rebuild(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        FolderRepository(db).add_folder(1, "StableFolder")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True

        # Restart & restore (runs rebuild_search_index() which touches temp.search_index)
        mgr.reset_state()
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=123456) is True
        client.send_file.reset_mock()

        # Immediate sync with no main_db writes must hit O(1) No-Op Skip (0 uploads)
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        client.send_file.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_health_compaction_breaks_early_on_disconnect(self, in_memory_db):
        from core_app.application.health.maintenance_service import HealthMaintenanceService

        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 123456
        state.group_id = -1001
        state.is_logged_in = True
        connected = {"value": True}
        client = MagicMock()
        client.is_connected = MagicMock(side_effect=lambda: connected["value"])
        state.client = client

        mgr1 = MagicMock()
        mgr1.DB_LABEL = "DB"
        mgr1.needs_idle_compaction.return_value = True
        mgr1._lock = asyncio.Lock()
        mgr1.db = MagicMock(_batch_depth=0, sync_manager=MagicMock(_busy_count=0, has_pending_changes=lambda: False))

        async def _drop_conn(*args, **kwargs):
            connected["value"] = False
            return False

        mgr1.sync_db_to_cloud = AsyncMock(side_effect=_drop_conn)

        mgr2 = MagicMock()
        mgr2.DB_LABEL = "share DB"
        mgr2.needs_idle_compaction.return_value = True
        mgr2._lock = asyncio.Lock()
        mgr2.db = MagicMock(_batch_depth=0, sync_manager=MagicMock(_busy_count=0, has_pending_changes=lambda: False))
        mgr2.sync_db_to_cloud = AsyncMock(return_value=True)
        state.share_metadata_manager = mgr2

        health_svc = HealthMaintenanceService(
            shared_state=state,
            main_db=in_memory_db.main_db,
            preview_cache=None,
            transfer_db=None,
            tg_history_cache=None,
            pack_publisher=None,
            metadata_manager=mgr1,
            stream_buffer=None,
            video_player=None,
        )
        assert await health_svc._run_db_compaction_check() == 0
        mgr1.sync_db_to_cloud.assert_awaited_once()
        mgr2.sync_db_to_cloud.assert_not_awaited()
