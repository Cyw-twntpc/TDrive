"""Pure zero-I/O state machine helpers for TDDB snapshot chain planning, GC, and conflict detection."""

from dataclasses import dataclass
from typing import Any, Optional, Sequence

from core_app.infrastructure.telegram.snapshot_codec import (
    KIND_BASE,
    KIND_DELTA,
    parse_snapshot_caption,
)


@dataclass(frozen=True)
class ScannedMessage:
    """Lightweight caption-only metadata collected from a Telegram storage group."""

    group_id: int
    msg_id: int
    date_ts: float
    text: str
    raw_msg: Any


@dataclass(frozen=True)
class RestoreCandidate:
    """Ordered candidate snapshot (either a TDDB epoch chain or a legacy single message)."""

    group_id: int
    base_msg: ScannedMessage
    deltas: tuple[ScannedMessage, ...]
    epoch_id: Optional[int]
    latest_date_ts: float
    is_legacy: bool
    has_gap: bool = False
    all_delta_refs: tuple[tuple[int, int, int], ...] = ()
    password_protected: bool = False

    @property
    def latest_msg_id(self) -> int:
        return self.deltas[-1].msg_id if self.deltas else self.base_msg.msg_id


@dataclass(frozen=True)
class RestorePlan:
    """Result of scanning storage groups for recoverable snapshot chains."""

    candidates: tuple[RestoreCandidate, ...]
    prev_base_ref: Optional[tuple[int, int]]
    max_msg_id_by_group: dict[int, int]


@dataclass(frozen=True)
class ConflictInfo:
    """Details about a newer remote TDDB message discovered by the Pre-Push Guard."""

    remote_group_id: int
    remote_msg_id: int
    remote_epoch_id: int
    remote_seq: int
    reason: str


@dataclass(frozen=True)
class GcPlan:
    """Two-phase GC deletion plan preserving the active base and one cold-backup base."""

    deletions_by_group: dict[int, list[int]]
    next_prev_base_ref: Optional[tuple[int, int]]


def extract_msg_date_ts(msg: Any) -> float:
    """Normalize Telethon message dates (datetime, float, int, or None) to float timestamps."""
    date_val = getattr(msg, "date", None)
    if date_val is None:
        return 0.0
    if hasattr(date_val, "timestamp"):
        try:
            return float(date_val.timestamp())
        except (ValueError, TypeError, OSError):
            return 0.0
    try:
        return float(date_val)
    except (ValueError, TypeError):
        return 0.0


def extract_msg_file_size(raw_msg: Any) -> int:
    """Extract Telegram document/file byte size from message metadata without downloading."""
    file_obj = getattr(raw_msg, "file", None)
    size = getattr(file_obj, "size", None) if file_obj is not None else None
    if isinstance(size, int) and not isinstance(size, bool) and size > 0:
        return size
    return 0


def build_restore_plan(
    scanned: Sequence[ScannedMessage],
    *,
    base_tag: str,
    delta_tag: str,
) -> RestorePlan:
    """Group caption-scanned messages into ordered TDDB chains and legacy fallback candidates."""
    deduped: dict[tuple[int, int], ScannedMessage] = {}
    for item in scanned:
        deduped[(int(item.group_id), int(item.msg_id))] = item

    max_msg_id_by_group: dict[int, int] = {}
    epoch_bases: dict[int, ScannedMessage] = {}
    epoch_deltas: dict[int, dict[int, ScannedMessage]] = {}
    legacy_bases: list[ScannedMessage] = []

    for msg in deduped.values():
        parsed = parse_snapshot_caption(msg.text, base_tag=base_tag, delta_tag=delta_tag)
        if parsed is None:
            continue

        prev_max = max_msg_id_by_group.get(msg.group_id, 0)
        if msg.msg_id > prev_max:
            max_msg_id_by_group[msg.group_id] = msg.msg_id

        if parsed.is_legacy or parsed.epoch_id is None:
            legacy_bases.append(msg)
            continue

        epoch_id = parsed.epoch_id
        if parsed.kind == KIND_BASE and parsed.seq == 0:
            existing = epoch_bases.get(epoch_id)
            if existing is None or (msg.date_ts, msg.msg_id) > (existing.date_ts, existing.msg_id):
                epoch_bases[epoch_id] = msg
        elif parsed.kind == KIND_DELTA and parsed.seq >= 1:
            seq_map = epoch_deltas.setdefault(epoch_id, {})
            existing_delta = seq_map.get(parsed.seq)
            if existing_delta is None or (msg.date_ts, msg.msg_id) > (existing_delta.date_ts, existing_delta.msg_id):
                seq_map[parsed.seq] = msg

    candidates: list[RestoreCandidate] = []
    for epoch_id, base_msg in epoch_bases.items():
        seq_map = epoch_deltas.get(epoch_id, {})
        contiguous: list[ScannedMessage] = []
        has_gap = False
        next_seq = 1
        while next_seq in seq_map:
            candidate_delta = seq_map[next_seq]
            if candidate_delta.group_id != base_msg.group_id:
                has_gap = True
                break
            contiguous.append(candidate_delta)
            next_seq += 1

        if any(seq > len(contiguous) for seq in seq_map):
            has_gap = True

        all_delta_refs = tuple(
            (d.group_id, d.msg_id, extract_msg_file_size(d.raw_msg)) for _s, d in sorted(seq_map.items())
        )
        base_parsed = parse_snapshot_caption(base_msg.text, base_tag=base_tag, delta_tag=delta_tag)
        password_protected = bool(base_parsed is not None and base_parsed.password_protected)
        if not password_protected:
            for delta_msg in seq_map.values():
                delta_parsed = parse_snapshot_caption(delta_msg.text, base_tag=base_tag, delta_tag=delta_tag)
                if delta_parsed is not None and delta_parsed.password_protected:
                    password_protected = True
                    break
        latest_ts = max([base_msg.date_ts, *(d.date_ts for d in contiguous)])
        candidates.append(
            RestoreCandidate(
                group_id=base_msg.group_id,
                base_msg=base_msg,
                deltas=tuple(contiguous),
                epoch_id=epoch_id,
                latest_date_ts=latest_ts,
                is_legacy=False,
                has_gap=has_gap,
                all_delta_refs=all_delta_refs,
                password_protected=password_protected,
            )
        )

    for legacy_msg in legacy_bases:
        candidates.append(
            RestoreCandidate(
                group_id=legacy_msg.group_id,
                base_msg=legacy_msg,
                deltas=(),
                epoch_id=None,
                latest_date_ts=legacy_msg.date_ts,
                is_legacy=True,
            )
        )

    candidates.sort(key=lambda c: (c.latest_date_ts, c.latest_msg_id), reverse=True)

    prev_base_ref: Optional[tuple[int, int]] = None
    if len(candidates) >= 2:
        second = candidates[1]
        prev_base_ref = (second.base_msg.group_id, second.base_msg.msg_id)

    return RestorePlan(
        candidates=tuple(candidates),
        prev_base_ref=prev_base_ref,
        max_msg_id_by_group=max_msg_id_by_group,
    )


def detect_remote_conflict(
    scanned: Sequence[ScannedMessage],
    *,
    base_tag: str,
    delta_tag: str,
    local_epoch_id: Optional[int],
    local_seq: int,
    last_known_msg_id: int,
) -> Optional[ConflictInfo]:
    """Detect newer remote TDDB writes strictly above ``last_known_msg_id``.

    Filtering by monotonic Telegram ``msg.id > last_known_msg_id`` eliminates false
    conflicts caused by Telegram hashtag search indexing lag returning cold-backup bases.
    """
    if local_epoch_id is None:
        return None

    newer_items: list[tuple[ScannedMessage, Optional[int], int, bool]] = []
    for msg in scanned:
        if msg.msg_id <= last_known_msg_id:
            continue
        parsed = parse_snapshot_caption(msg.text, base_tag=base_tag, delta_tag=delta_tag)
        if parsed is None:
            continue
        if parsed.is_legacy or parsed.epoch_id is None:
            newer_items.append((msg, None, 0, True))
        else:
            newer_items.append((msg, parsed.epoch_id, parsed.seq, False))

    if not newer_items:
        return None

    newer_items.sort(key=lambda entry: entry[0].msg_id, reverse=True)
    for msg, remote_epoch_id, remote_seq, is_legacy in newer_items:
        if is_legacy or remote_epoch_id is None:
            return ConflictInfo(
                remote_group_id=msg.group_id,
                remote_msg_id=msg.msg_id,
                remote_epoch_id=0,
                remote_seq=0,
                reason="remote_legacy_snapshot_advanced",
            )
        if remote_epoch_id != local_epoch_id:
            return ConflictInfo(
                remote_group_id=msg.group_id,
                remote_msg_id=msg.msg_id,
                remote_epoch_id=remote_epoch_id,
                remote_seq=remote_seq,
                reason="remote_epoch_advanced",
            )
        if remote_seq > local_seq:
            return ConflictInfo(
                remote_group_id=msg.group_id,
                remote_msg_id=msg.msg_id,
                remote_epoch_id=remote_epoch_id,
                remote_seq=remote_seq,
                reason="remote_seq_advanced",
            )
    return None


def should_publish_base(
    *,
    enable_incremental: bool,
    force_base: bool,
    current_epoch_id: Optional[int],
    current_seq: int,
    base_group_id: Optional[int],
    target_group_id: int,
    page_size: int,
    synced_page_size: Optional[int],
    dirty_pages: int,
    total_pages: int,
    cumulative_delta_bytes: int,
    base_payload_bytes: int,
    max_deltas: int,
    dirty_ratio_threshold: float,
    delta_size_ratio: float,
    delta_size_min_bytes: int,
) -> tuple[bool, str]:
    """Return ``(publish_base, reason)`` for the next snapshot upload."""
    if not enable_incremental:
        return True, "incremental_disabled"
    if force_base:
        return True, "force_base"
    if current_epoch_id is None:
        return True, "no_epoch"
    if base_group_id is not None and base_group_id != target_group_id:
        return True, "group_rotated"
    if synced_page_size is not None and page_size != synced_page_size:
        return True, "page_size_changed"
    if current_seq >= max_deltas:
        return True, "max_deltas_reached"
    if total_pages > 0 and (dirty_pages / total_pages) >= dirty_ratio_threshold:
        return True, "dirty_ratio_exceeded"
    size_limit = max(delta_size_min_bytes, int(base_payload_bytes * delta_size_ratio))
    if base_payload_bytes > 0 and cumulative_delta_bytes >= size_limit:
        return True, "delta_size_exceeded"
    return False, "delta"


def plan_compaction_gc(
    *,
    new_base_ref: tuple[int, int],
    old_base_ref: Optional[tuple[int, int]],
    prev_base_ref: Optional[tuple[int, int]],
    old_delta_refs: Sequence[tuple[int, int, int]],
) -> GcPlan:
    """Plan two-phase GC deletions after a new BASE upload completes.

    Always keeps ``new_base_ref`` plus one cold-backup base (``old_base_ref`` when distinct).
    """
    keep: set[tuple[int, int]] = {new_base_ref}
    if old_base_ref is not None and old_base_ref != new_base_ref:
        next_prev_base_ref: Optional[tuple[int, int]] = old_base_ref
    elif prev_base_ref is not None and prev_base_ref != new_base_ref:
        next_prev_base_ref = prev_base_ref
    else:
        next_prev_base_ref = None

    if next_prev_base_ref is not None:
        keep.add(next_prev_base_ref)

    to_delete: dict[int, set[int]] = {}
    for gid, mid, _size in old_delta_refs:
        if (gid, mid) not in keep:
            to_delete.setdefault(gid, set()).add(mid)

    if prev_base_ref is not None and prev_base_ref not in keep:
        to_delete.setdefault(prev_base_ref[0], set()).add(prev_base_ref[1])

    deletions_by_group = {gid: sorted(ids) for gid, ids in to_delete.items() if ids}
    return GcPlan(
        deletions_by_group=deletions_by_group,
        next_prev_base_ref=next_prev_base_ref,
    )
