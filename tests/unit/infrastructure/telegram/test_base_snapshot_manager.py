"""Unit contract tests for BaseCloudSnapshotManager group discovery, coalescing, and reset."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core_app.infrastructure.telegram.base_snapshot_manager import BaseCloudSnapshotManager


class _DummySnapshotManager(BaseCloudSnapshotManager):
    SNAPSHOT_TAG = "#TDRIVE_TEST_SNAP"
    DB_LABEL = "TestDB"


def _make_shared_state(*, logged_in: bool = True, connected: bool = True, group_id: int = 100, api_id: int = 12345):
    client = MagicMock()
    client.is_connected.return_value = connected
    return SimpleNamespace(
        is_logged_in=logged_in,
        client=client,
        group_id=group_id,
        api_id=api_id,
        group_id_map={1: group_id, 2: group_id + 1},
        loop=None,
    )


@pytest.mark.unit
class TestBaseCloudSnapshotManager:
    """Verify BaseCloudSnapshotManager shared snapshot discovery and sync-coalescing invariants."""

    def test_collect_group_ids_deduplicates_preserving_order(self):
        db = SimpleNamespace()
        state = _make_shared_state(group_id=100)
        mgr = _DummySnapshotManager(db, state)

        ids = mgr._collect_group_ids([200, 100, 200])
        assert ids == [200, 100, 101]

    def test_reset_state_clears_cached_pointers(self):
        mgr = _DummySnapshotManager(SimpleNamespace(), _make_shared_state())
        mgr._last_snapshot_msg_id = 42
        mgr._last_snapshot_group_id = 100
        mgr._clutter_cleaned = True
        mgr._sync_pending = True

        mgr.reset_state()

        assert mgr._last_snapshot_msg_id is None
        assert mgr._last_snapshot_group_id is None
        assert mgr._clutter_cleaned is False
        assert mgr._sync_pending is False

    @pytest.mark.asyncio
    async def test_find_latest_snapshot_message_selects_newest_across_groups(self):
        mgr = _DummySnapshotManager(SimpleNamespace(), _make_shared_state())

        older = SimpleNamespace(id=10, text="header #TDRIVE_TEST_SNAP", date=datetime(2025, 1, 1, tzinfo=timezone.utc))
        newer = SimpleNamespace(id=20, text="header #TDRIVE_TEST_SNAP", date=datetime(2026, 1, 1, tzinfo=timezone.utc))

        client = MagicMock()
        client.iter_messages.side_effect = lambda gid, limit=50: [older] if gid == 100 else [newer]

        msg, selected_gid = await mgr._find_latest_snapshot_message(client, [100, 101])
        assert msg is newer
        assert selected_gid == 101

    @pytest.mark.asyncio
    async def test_trigger_background_sync_skips_when_logged_out_or_disconnected(self):
        mgr_out = _DummySnapshotManager(SimpleNamespace(), _make_shared_state(logged_in=False))
        assert await mgr_out._trigger_background_sync() is None

        mgr_disc = _DummySnapshotManager(SimpleNamespace(), _make_shared_state(connected=False))
        assert await mgr_disc._trigger_background_sync() is None

    @pytest.mark.asyncio
    async def test_trigger_background_sync_coalesces_concurrent_triggers(self):
        state = _make_shared_state()
        mgr = _DummySnapshotManager(SimpleNamespace(), state)

        gate = asyncio.Event()
        calls = 0

        async def _fake_sync(_client, _gid, _aid):
            nonlocal calls
            async with mgr._lock:
                calls += 1
                if calls == 1:
                    await gate.wait()
                return True

        mgr.sync_db_to_cloud = AsyncMock(side_effect=_fake_sync)

        first = asyncio.create_task(mgr._trigger_background_sync())
        await asyncio.sleep(0.02)

        # Second trigger while locked must coalesce instead of running concurrently
        second_res = await mgr._trigger_background_sync()
        assert second_res is None
        assert mgr._sync_pending is True

        gate.set()
        assert await first is True
        assert calls == 2
