"""Unit tests for local machine-bound encrypted snapshot cache (db_cache/)."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core_app.application.auth.auth_service import AuthService
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.infrastructure.telegram.snapshot_cache import (
    clear_snapshot_cache,
    get_cache_file_path,
    get_snapshot_cache_dir,
    read_cached_snapshot,
    write_cached_snapshot,
)
from core_app.infrastructure.telegram.snapshot_codec import DEFAULT_PAGE_SIZE


class _CacheTestStore:
    def __init__(self):
        self._next_id = 1
        self.messages: list[MagicMock] = []
        self.download_calls: list[int] = []

    async def send_file(self, gid: int, file=None, caption: str = ""):
        payload = file.read() if hasattr(file, "read") else bytes(file)
        mid = self._next_id
        self._next_id += 1
        msg = MagicMock()
        msg.id = mid
        msg.text = caption
        msg.date = datetime.fromtimestamp(float(mid), tz=timezone.utc)

        async def _dl(file=bytes, _p=payload, _m=mid):
            self.download_calls.append(_m)
            return _p

        msg.download_media = AsyncMock(side_effect=_dl)
        self.messages.append(msg)
        return msg

    async def delete_messages(self, gid: int, ids: list[int]):
        id_set = set(ids)
        self.messages = [m for m in self.messages if m.id not in id_set]

    async def get_messages(self, gid: int, limit: int = 10, search: str | None = None):
        msgs = list(reversed(self.messages))
        if search:
            msgs = [m for m in msgs if search in (m.text or "")]
        return msgs[:limit]

    def iter_messages(self, gid: int, limit: int = 50):
        async def _gen():
            for m in list(reversed(self.messages))[:limit]:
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


class TestSnapshotCacheUnit:
    def test_subkey_domain_isolation_and_account_isolation(self):
        raw = b"SQLite format 3\x00" + b"X" * (DEFAULT_PAGE_SIZE - 16)
        assert write_cached_snapshot("main_db", 111, epoch_id=9, seq=3, raw_sqlite=raw) is True

        # Exact scope & account match succeeds
        loaded = read_cached_snapshot("main_db", 111)
        assert loaded is not None
        assert loaded[0].epoch_id == 9
        assert loaded[0].seq == 3
        assert loaded[1] == raw

        # Different account cannot read
        assert read_cached_snapshot("main_db", 222) is None

        # Copying main_db cache file to share_db path fails HMAC sub-key check
        src = get_cache_file_path("main_db", 111)
        dst = get_cache_file_path("share_db", 111)
        dst.write_bytes(src.read_bytes())
        assert read_cached_snapshot("share_db", 111) is None

        # Truncated/corrupted cache file returns None safely
        src.write_bytes(src.read_bytes()[:10])
        assert read_cached_snapshot("main_db", 111) is None

    def test_write_failure_is_fault_tolerant(self):
        raw = b"SQLite format 3\x00" + b"Y" * (DEFAULT_PAGE_SIZE - 16)
        with patch("core_app.infrastructure.telegram.snapshot_cache.os.replace", side_effect=PermissionError("locked")):
            assert write_cached_snapshot("main_db", 111, epoch_id=1, seq=0, raw_sqlite=raw) is False

    @pytest.mark.asyncio
    async def test_cold_start_cache_hit_and_delta_catchup(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 555666
        mgr = MetadataManager(db, state)
        store = _CacheTestStore()
        client = store.build_client()

        # Upload base (msg 1) + 1 delta (msg 2)
        FolderRepository(db).add_folder(1, "BaseFolder")
        assert await mgr.sync_db_to_cloud(client, -1001, 555666) is True
        FolderRepository(db).add_folder(1, "DeltaOne")
        assert await mgr.sync_db_to_cloud(client, -1001, 555666) is True

        # Exact cache hit -> ZERO network downloads, while preserving delta refs and base size for GC
        mgr.reset_state()
        store.download_calls.clear()
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=555666) is True
        assert store.download_calls == []
        assert [mid for _g, mid, _sz in mgr._epoch_delta_refs] == [2]
        assert mgr._base_payload_bytes > 0

        # Subsequent compaction must delete prior delta msg 2 even after a cache-hit cold start
        assert await mgr.sync_db_to_cloud(client, -1001, 555666, force_base=True) is True
        assert all(m.id != 2 for m in store.messages)

        # Advance remote with 3 more deltas without updating local cache
        with patch("core_app.infrastructure.telegram.base_snapshot_manager.write_cached_snapshot", return_value=True):
            for idx in range(3):
                FolderRepository(db).add_folder(1, f"RemoteDelta_{idx}")
                assert await mgr.sync_db_to_cloud(client, -1001, 555666) is True

        # Restart -> only downloads the 3 missing deltas (never re-downloads BASE)
        mgr.reset_state()
        store.download_calls.clear()
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=555666) is True
        assert len(store.download_calls) == 3
        names = [r[0] for r in db._get_conn().execute("SELECT name FROM folders").fetchall()]
        assert "RemoteDelta_2" in names

    @pytest.mark.asyncio
    async def test_fast_path_2_prev_sha_mismatch_falls_back_to_full_cloud_rebuild(self, in_memory_db):
        db = in_memory_db.main_db
        state = SharedState(loop=asyncio.get_running_loop())
        state.api_id = 777888
        mgr = MetadataManager(db, state)
        store = _CacheTestStore()
        client = store.build_client()

        FolderRepository(db).add_folder(1, "EpochBase")
        assert await mgr.sync_db_to_cloud(client, -1001, 777888) is True
        epoch_id = mgr._current_epoch_id
        assert epoch_id is not None

        FolderRepository(db).add_folder(1, "EpochDelta1")
        assert await mgr.sync_db_to_cloud(client, -1001, 777888) is True

        # Overwrite local cache with a valid envelope for (epoch_id, seq=0) whose bytes don't match cloud BASE
        stale_raw = b"SQLite format 3\x00" + b"Q" * (DEFAULT_PAGE_SIZE - 16)
        assert write_cached_snapshot("main_db", 777888, epoch_id=epoch_id, seq=0, raw_sqlite=stale_raw) is True

        mgr.reset_state()
        store.download_calls.clear()
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=777888) is True
        # Fast-path 2 failed on prev_sha256 mismatch and fell back to full cloud rebuild (BASE + DELTA 1)
        assert 1 in store.download_calls and 2 in store.download_calls
        names = [r[0] for r in db._get_conn().execute("SELECT name FROM folders").fetchall()]
        assert "EpochDelta1" in names

    def test_auth_cleanup_clears_db_cache_directory(self):
        raw = b"SQLite format 3\x00" + b"Z" * (DEFAULT_PAGE_SIZE - 16)
        assert write_cached_snapshot("main_db", 123, epoch_id=5, seq=0, raw_sqlite=raw) is True
        assert get_snapshot_cache_dir().exists()

        auth = AuthService(SharedState())
        auth._cleanup_local_user_data()
        assert not get_snapshot_cache_dir().exists()
        assert clear_snapshot_cache() is True
