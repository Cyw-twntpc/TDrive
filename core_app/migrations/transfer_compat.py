"""Compatibility repair hooks for v2.3.0 stalled transfer queue states (no schema changes)."""

import logging
import sqlite3
import time

logger = logging.getLogger(__name__)

_STALLED_STATUSES = ("queued", "pending", "transferring")


def repair_v230_stalled_transfer_queue(cursor: sqlite3.Cursor) -> dict[str, int]:
    """Idempotently normalize orphaned v2.3.0 queued/pending/transferring rows to resumable states.

    - Reconciles any active/queued parent ``main_tasks`` row whose ``sub_tasks`` are all
      already ``completed`` directly to ``completed``.
    - Moves remaining orphaned ``queued``, ``pending``, or ``transferring`` rows in both
      ``main_tasks`` and ``sub_tasks`` to ``paused`` while preserving ``task_progress`` rows.
    """
    now = time.time()
    placeholders = ",".join("?" for _ in _STALLED_STATUSES)

    # First reconcile parents whose children all finished before an abnormal exit/upgrade.
    cur = cursor.execute(
        f"""
        UPDATE main_tasks
        SET status = 'completed', updated_at = ?
        WHERE status IN ({placeholders})
          AND EXISTS (
              SELECT 1 FROM sub_tasks s
              WHERE s.main_task_id = main_tasks.task_id
          )
          AND NOT EXISTS (
              SELECT 1 FROM sub_tasks s
              WHERE s.main_task_id = main_tasks.task_id
                AND s.status != 'completed'
          )
        """,
        (now, *_STALLED_STATUSES),
    )
    reconciled_completed = int(cur.rowcount or 0)

    # Move remaining orphaned queued/pending/transferring tasks to paused so the user can resume them.
    cur = cursor.execute(
        f"UPDATE main_tasks SET status = 'paused', updated_at = ? WHERE status IN ({placeholders})",
        (now, *_STALLED_STATUSES),
    )
    paused_main = int(cur.rowcount or 0)

    cur = cursor.execute(
        f"UPDATE sub_tasks SET status = 'paused' WHERE status IN ({placeholders})",
        _STALLED_STATUSES,
    )
    paused_sub = int(cur.rowcount or 0)

    if reconciled_completed or paused_main or paused_sub:
        logger.info(
            "v2.3.0 transfer queue compat repair: reconciled_completed=%d, paused_main=%d, paused_sub=%d",
            reconciled_completed,
            paused_main,
            paused_sub,
        )

    return {
        "reconciled_completed": reconciled_completed,
        "paused_main_tasks": paused_main,
        "paused_sub_tasks": paused_sub,
    }


def migrate_transfer_db_compat(cursor: sqlite3.Cursor) -> None:
    """SchemaMigration wrapper running v2.3.0 stalled-queue normalization on transfer_db."""
    repair_v230_stalled_transfer_queue(cursor)
