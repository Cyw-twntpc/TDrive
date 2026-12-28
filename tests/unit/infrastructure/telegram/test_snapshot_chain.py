"""Unit tests for pure TDDB snapshot chain planning, conflict detection, and GC planning."""

from core_app.infrastructure.telegram.snapshot_chain import (
    ScannedMessage,
    build_restore_plan,
    detect_remote_conflict,
    plan_compaction_gc,
    should_publish_base,
)
from core_app.infrastructure.telegram.snapshot_codec import (
    KIND_BASE,
    KIND_DELTA,
    format_snapshot_caption,
)

BASE_TAG = "#tdrive_db_snapshot"
DELTA_TAG = "#tdrive_db_delta"


def _msg(gid: int, mid: int, ts: float, text: str) -> ScannedMessage:
    return ScannedMessage(group_id=gid, msg_id=mid, date_ts=ts, text=text, raw_msg={"id": mid, "gid": gid})


class TestBuildRestorePlan:
    def test_orders_epochs_keeps_cold_backup_and_stops_at_delta_gap(self):
        e_old = 0x1001
        e_new = 0x2002
        scanned = [
            # Old epoch in group 1
            _msg(-1001, 10, 100.0, format_snapshot_caption(BASE_TAG, kind=KIND_BASE, epoch_id=e_old, seq=0)),
            # New epoch in group 2 with seq 1, 2, and a gap before seq 4
            _msg(-1002, 20, 200.0, format_snapshot_caption(BASE_TAG, kind=KIND_BASE, epoch_id=e_new, seq=0)),
            _msg(-1002, 21, 210.0, format_snapshot_caption(DELTA_TAG, kind=KIND_DELTA, epoch_id=e_new, seq=1)),
            _msg(-1002, 22, 220.0, format_snapshot_caption(DELTA_TAG, kind=KIND_DELTA, epoch_id=e_new, seq=2)),
            _msg(-1002, 24, 240.0, format_snapshot_caption(DELTA_TAG, kind=KIND_DELTA, epoch_id=e_new, seq=4)),
            # Duplicate entry for msg 22 should be deduped
            _msg(-1002, 22, 220.0, format_snapshot_caption(DELTA_TAG, kind=KIND_DELTA, epoch_id=e_new, seq=2)),
            # Unrelated message ignored
            _msg(-1002, 99, 999.0, "regular file chunk"),
        ]

        plan = build_restore_plan(scanned, base_tag=BASE_TAG, delta_tag=DELTA_TAG)
        assert len(plan.candidates) == 2
        newest = plan.candidates[0]
        assert newest.epoch_id == e_new
        assert [d.msg_id for d in newest.deltas] == [21, 22]
        assert newest.has_gap is True
        assert [mid for _gid, mid, _sz in newest.all_delta_refs] == [21, 22, 24]
        assert plan.candidates[1].has_gap is False
        assert plan.prev_base_ref == (-1001, 10)
        assert plan.max_msg_id_by_group == {-1001: 10, -1002: 24}

    def test_mixes_legacy_snapshots_in_chronological_order(self):
        e_old = 0x1001
        scanned = [
            _msg(-1001, 10, 100.0, format_snapshot_caption(BASE_TAG, kind=KIND_BASE, epoch_id=e_old, seq=0)),
            _msg(-1001, 50, 300.0, "#tdrive_db_snapshot"),
        ]
        plan = build_restore_plan(scanned, base_tag=BASE_TAG, delta_tag=DELTA_TAG)
        assert len(plan.candidates) == 2
        assert plan.candidates[0].is_legacy is True
        assert plan.candidates[0].base_msg.msg_id == 50
        assert plan.prev_base_ref == (-1001, 10)


class TestDetectRemoteConflict:
    def test_ignores_old_cold_backup_below_last_known_msg_id(self):
        """Prevents Telegram hashtag search indexing lag from causing false self-conflicts."""
        e_old = 0xAAAA
        e_new = 0xBBBB
        scanned = [
            _msg(-1001, 100, 100.0, format_snapshot_caption(BASE_TAG, kind=KIND_BASE, epoch_id=e_old, seq=0)),
            _msg(-1001, 200, 200.0, format_snapshot_caption(BASE_TAG, kind=KIND_BASE, epoch_id=e_new, seq=0)),
        ]
        # Even if search only returned cold-backup msg 100 (e_old), msg_id <= 200 must be ignored!
        assert (
            detect_remote_conflict(
                scanned,
                base_tag=BASE_TAG,
                delta_tag=DELTA_TAG,
                local_epoch_id=e_new,
                local_seq=0,
                last_known_msg_id=200,
            )
            is None
        )

    def test_detects_remote_epoch_and_seq_advance_above_last_known_msg_id(self):
        e_local = 0x1111
        e_other = 0x2222

        # Remote epoch change at msg_id=250 > last_known_msg_id=200
        conflict_epoch = detect_remote_conflict(
            [_msg(-1001, 250, 300.0, format_snapshot_caption(BASE_TAG, kind=KIND_BASE, epoch_id=e_other, seq=0))],
            base_tag=BASE_TAG,
            delta_tag=DELTA_TAG,
            local_epoch_id=e_local,
            local_seq=3,
            last_known_msg_id=200,
        )
        assert conflict_epoch is not None
        assert conflict_epoch.reason == "remote_epoch_advanced"
        assert conflict_epoch.remote_msg_id == 250

        # Remote seq advance in same epoch at msg_id=210 > last_known_msg_id=200
        conflict_seq = detect_remote_conflict(
            [_msg(-1001, 210, 250.0, format_snapshot_caption(DELTA_TAG, kind=KIND_DELTA, epoch_id=e_local, seq=4))],
            base_tag=BASE_TAG,
            delta_tag=DELTA_TAG,
            local_epoch_id=e_local,
            local_seq=3,
            last_known_msg_id=200,
        )
        assert conflict_seq is not None
        assert conflict_seq.reason == "remote_seq_advanced"
        assert conflict_seq.remote_seq == 4

    def test_detects_newer_legacy_snapshot_as_conflict(self):
        conflict_legacy = detect_remote_conflict(
            [_msg(-1001, 260, 400.0, "#tdrive_db_snapshot")],
            base_tag=BASE_TAG,
            delta_tag=DELTA_TAG,
            local_epoch_id=0x1111,
            local_seq=2,
            last_known_msg_id=200,
        )
        assert conflict_legacy is not None
        assert conflict_legacy.reason == "remote_legacy_snapshot_advanced"
        assert conflict_legacy.remote_msg_id == 260


class TestShouldPublishBaseAndGc:
    def _base_kwargs(self, **overrides):
        params = dict(
            enable_incremental=True,
            force_base=False,
            current_epoch_id=123,
            current_seq=5,
            base_group_id=-1001,
            target_group_id=-1001,
            page_size=4096,
            synced_page_size=4096,
            dirty_pages=2,
            total_pages=100,
            cumulative_delta_bytes=8192,
            base_payload_bytes=200_000,
            max_deltas=25,
            dirty_ratio_threshold=0.40,
            delta_size_ratio=0.25,
            delta_size_min_bytes=64 * 1024,
        )
        params.update(overrides)
        return params

    def test_all_base_triggers(self):
        assert should_publish_base(**self._base_kwargs()) == (False, "delta")
        assert should_publish_base(**self._base_kwargs(enable_incremental=False)) == (True, "incremental_disabled")
        assert should_publish_base(**self._base_kwargs(force_base=True)) == (True, "force_base")
        assert should_publish_base(**self._base_kwargs(current_epoch_id=None)) == (True, "no_epoch")
        assert should_publish_base(**self._base_kwargs(target_group_id=-1002)) == (True, "group_rotated")
        assert should_publish_base(**self._base_kwargs(page_size=8192)) == (True, "page_size_changed")
        assert should_publish_base(**self._base_kwargs(current_seq=25)) == (True, "max_deltas_reached")
        assert should_publish_base(**self._base_kwargs(dirty_pages=40)) == (True, "dirty_ratio_exceeded")
        assert should_publish_base(**self._base_kwargs(cumulative_delta_bytes=70_000)) == (True, "delta_size_exceeded")

    def test_plan_compaction_gc_keeps_active_and_one_cold_backup(self):
        gc = plan_compaction_gc(
            new_base_ref=(-1002, 300),
            old_base_ref=(-1001, 200),
            prev_base_ref=(-1001, 100),
            old_delta_refs=[(-1001, 201, 1024), (-1001, 202, 1024)],
        )
        assert gc.next_prev_base_ref == (-1001, 200)
        assert gc.deletions_by_group == {-1001: [100, 201, 202]}
