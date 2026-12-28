"""Local machine-bound encrypted snapshot cache with per-DB HMAC sub-key isolation."""

import hashlib
import hmac
import logging
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Optional

from core_app.core import crypto_handler as cr
from core_app.core import utils
from core_app.infrastructure.telegram.snapshot_codec import (
    DEFAULT_PAGE_SIZE,
    SnapshotHeader,
    decode_base_envelope,
    encode_base_envelope,
)

logger = logging.getLogger(__name__)


def get_snapshot_cache_dir() -> Path:
    """Return the writable ``db_cache`` directory under the active user_data root."""
    return utils.get_user_data_dir() / "db_cache"


def get_cache_file_path(db_scope: str, api_id: int) -> Path:
    """Compute a per-database, per-account cache filename without exposing raw api_id."""
    account_digest = hashlib.sha256(f"tdrive-db-cache:{api_id}".encode("utf-8")).hexdigest()[:16]
    return get_snapshot_cache_dir() / f"{db_scope}_{account_digest}.cache"


def get_cache_file_size(db_scope: str, api_id: int) -> int:
    """Return the on-disk byte size of the encrypted local cache file, or 0 if unavailable."""
    if not db_scope or not api_id:
        return 0
    try:
        cache_path = get_cache_file_path(db_scope, api_id)
        return int(cache_path.stat().st_size) if cache_path.is_file() else 0
    except OSError:
        return 0


def _derive_cache_subkey(db_scope: str, api_id: int) -> bytes:
    """Derive a domain-separated AES-256 sub-key from the machine-bound local key."""
    base_key = cr.get_local_encryption_key(str(api_id))
    return hmac.new(
        base_key,
        f"tdrive-db-cache-v1:{db_scope}".encode("utf-8"),
        hashlib.sha256,
    ).digest()


def write_cached_snapshot(
    db_scope: str,
    api_id: int,
    epoch_id: int,
    seq: int,
    raw_sqlite: bytes,
    *,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> bool:
    """Atomically encrypt and persist a materialized SQLite snapshot locally.

    Always fault-tolerant: returns False on keyring/disk/permission errors instead
    of interrupting an already-successful cloud sync.
    """
    if not db_scope or not api_id or not raw_sqlite:
        return False
    tmp_path: Optional[Path] = None
    try:
        cache_path = get_cache_file_path(db_scope, api_id)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        envelope = encode_base_envelope(raw_sqlite, epoch_id=epoch_id, seq=seq, page_size=page_size)
        subkey = _derive_cache_subkey(db_scope, api_id)
        encrypted = cr.encrypt(envelope, subkey)

        tmp_path = cache_path.parent / f".{cache_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
        with open(tmp_path, "wb") as handle:
            handle.write(encrypted)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, cache_path)
        tmp_path = None
        return True
    except Exception as exc:
        logger.warning("Skipping local snapshot cache write for %s: %s", db_scope, exc)
        return False
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def read_cached_snapshot(db_scope: str, api_id: int) -> Optional[tuple[SnapshotHeader, bytes]]:
    """Load, decrypt, and SHA-256 verify a locally cached snapshot, or return None."""
    if not db_scope or not api_id:
        return None
    try:
        cache_path = get_cache_file_path(db_scope, api_id)
        if not cache_path.is_file():
            return None
        encrypted = cache_path.read_bytes()
        if not encrypted:
            return None
        subkey = _derive_cache_subkey(db_scope, api_id)
        envelope = cr.decrypt(encrypted, subkey)
        return decode_base_envelope(envelope, require_seq_zero=False)
    except Exception as exc:
        logger.debug("Local snapshot cache miss/invalid for %s: %s", db_scope, exc)
        return None


def clear_snapshot_cache() -> bool:
    """Remove the entire ``db_cache`` directory with short retries for account isolation on logout."""
    cache_dir = get_snapshot_cache_dir()
    if not cache_dir.exists():
        return True
    retry_delays = (0.05, 0.15)
    for attempt in range(len(retry_delays) + 1):
        try:
            shutil.rmtree(cache_dir)
            logger.info("Cleared local encrypted snapshot cache directory.")
            return True
        except FileNotFoundError:
            return True
        except OSError as exc:
            if attempt < len(retry_delays):
                time.sleep(retry_delays[attempt])
            else:
                logger.warning("Failed to clear local snapshot cache '%s': %s", cache_dir, exc)
    return False
