"""Local SQLite health checks, quarantine recovery, and orphan issue pruning."""

import asyncio
import logging
from typing import Any, Optional

from core_app.application.health._common import log_health_event


async def _check_one_local_db(
    name: str,
    db_obj: Any,
    repair_method: str,
    health_logger: Optional[logging.Logger],
) -> dict[str, Any]:
    """Check one local SQLite DB via quick_check and invoke its quarantine repair on failure."""
    if db_obj is None:
        return {"ok": True, "repaired": False, "detail": "not_wired", "stats": None}

    def _run() -> dict[str, Any]:
        quick_check = getattr(db_obj, "quick_check", None)
        if not callable(quick_check):
            return {"ok": True, "repaired": False, "detail": "unsupported", "stats": None}
        ok, detail = quick_check()
        repaired = False
        stats: Any = None
        if not ok:
            repair_fn = getattr(db_obj, repair_method, None)
            if callable(repair_fn):
                stats = repair_fn()
                repaired = True
        if name == "preview_cache_db":
            cleanup_fn = getattr(db_obj, "cleanup_orphan_blobs", None)
            if callable(cleanup_fn):
                cleanup_fn()
            prune_fn = getattr(db_obj, "prune_missing_blobs", None)
            if callable(prune_fn):
                pruned = prune_fn()
                if pruned:
                    stats = dict(stats) if isinstance(stats, dict) else {}
                    stats["pruned_missing_blobs"] = int(pruned)
        return {"ok": bool(ok), "repaired": repaired, "detail": str(detail), "stats": stats}

    try:
        outcome = await asyncio.to_thread(_run)
    except Exception as exc:
        outcome = {"ok": False, "repaired": False, "detail": str(exc), "stats": None}
        log_health_event(health_logger, logging.ERROR, "local_db_check_error", db=name, error=str(exc))
        return outcome

    if not outcome["ok"]:
        log_health_event(
            health_logger,
            logging.WARNING,
            "local_db_repaired" if outcome["repaired"] else "local_db_corrupt",
            db=name,
            detail=outcome["detail"],
            stats=outcome["stats"],
        )
    return outcome


async def check_and_repair_local_dbs(
    preview_cache: Any,
    transfer_db: Any,
    tg_history_cache: Any,
    health_logger: Optional[logging.Logger],
) -> dict[str, Any]:
    """Run PRAGMA quick_check and self-repair on all local SQLite caches/databases."""
    transfer_res = await _check_one_local_db(
        "transfer_db", transfer_db, "quarantine_and_salvage", health_logger
    )
    preview_res = await _check_one_local_db(
        "preview_cache_db", preview_cache, "quarantine_and_rebuild", health_logger
    )
    history_res = await _check_one_local_db(
        "tg_history_db", tg_history_cache, "quarantine_and_rebuild", health_logger
    )
    return {
        "transfer_db": transfer_res,
        "preview_cache_db": preview_res,
        "tg_history_db": history_res,
        "repaired_any": bool(
            transfer_res["repaired"] or preview_res["repaired"] or history_res["repaired"]
        ),
    }


def _load_live_file_hashes(main_db: Any) -> set[str]:
    """Return all non-empty file hashes currently present in main_db.files."""
    with main_db.locked_connection() as conn:
        rows = conn.execute(
            "SELECT DISTINCT hash FROM files WHERE hash IS NOT NULL AND hash != ''"
        ).fetchall()
    return {str(row[0]) for row in rows if row[0]}


async def prune_orphan_health_issues(
    main_db: Any,
    state_store: Any,
    health_logger: Optional[logging.Logger],
) -> int:
    """Drop health_state item_issues (including non_media/quarantined) for deleted files."""
    if main_db is None or state_store is None:
        return 0
    try:
        live_hashes = await asyncio.to_thread(_load_live_file_hashes, main_db)
    except Exception as exc:
        log_health_event(health_logger, logging.DEBUG, "orphan_issue_prune_skipped", error=str(exc))
        return 0
    if not live_hashes:
        # Never wipe state before the cloud DB snapshot has populated main_db.
        return 0
    removed = state_store.prune_orphan_issues(live_hashes)
    if removed > 0:
        log_health_event(health_logger, logging.INFO, "orphan_health_issues_pruned", removed=removed)
    return removed
