import base64
import contextlib
import json
import os
import logging
import shutil
import sqlite3
import struct
import threading
import time
from typing import BinaryIO, Callable, Iterator, Optional
import zlib
from typing import Tuple, Any

logger = logging.getLogger(__name__)

_BYTES_MARKER = "__tdrive_bytes__"
MAX_WAL_RECORD_BYTES = 16 * 1024 * 1024


def _encode_param(value: Any) -> Any:
    """Convert SQL parameters (including bytes BLOBs) into JSON-serializable structures."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {_BYTES_MARKER: base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, list):
        return [_encode_param(v) for v in value]
    if isinstance(value, tuple):
        return [_encode_param(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _encode_param(v) for k, v in value.items()}
    return value


def _decode_param(value: Any) -> Any:
    """Restore JSON-encoded SQL parameters (including marked bytes BLOBs) to Python values."""
    if isinstance(value, dict):
        if len(value) == 1 and _BYTES_MARKER in value and isinstance(value[_BYTES_MARKER], str):
            return base64.b64decode(value[_BYTES_MARKER].encode("ascii"))
        return {k: _decode_param(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode_param(v) for v in value]
    return value


def _encode_record(sql: str, params: Tuple[Any, ...]) -> bytes:
    """Serialize a SQL statement and parameter tuple into UTF-8 JSON bytes."""
    encoded_params = [_encode_param(p) for p in (params or ())]
    return json.dumps([sql, encoded_params], separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _decode_record(data: bytes) -> Tuple[str, Tuple[Any, ...]]:
    """Deserialize UTF-8 JSON WAL payload into (sql, params_tuple) after structural validation."""
    payload = json.loads(data.decode("utf-8"))
    if (
        not isinstance(payload, list)
        or len(payload) != 2
        or not isinstance(payload[0], str)
        or not isinstance(payload[1], list)
    ):
        raise ValueError("Invalid WAL record structure")
    sql = payload[0]
    params = tuple(_decode_param(v) for v in payload[1])
    return sql, params


def _iter_valid_wal_frames(
    stream: BinaryIO,
    file_size: int,
    *,
    on_corruption: Optional[Callable[[str], None]] = None,
    path_label: str = "<stream>",
) -> Iterator[bytes]:
    """Yield CRC32-verified WAL frame payloads from a binary stream, stopping on first corruption."""
    while True:
        header = stream.read(4)
        if not header:
            break  # EOF reached safely
        if len(header) < 4:
            msg = f"Incomplete length header found in {path_label}. Safe truncation applied."
            logger.warning(msg)
            if on_corruption is not None:
                on_corruption(msg)
            break

        data_len = struct.unpack("<I", header)[0]
        remaining = max(0, file_size - stream.tell())
        if data_len == 0 or data_len > MAX_WAL_RECORD_BYTES or (data_len + 4) > remaining:
            msg = (
                f"Invalid/corrupted WAL record length {data_len} in {path_label} "
                f"(remaining={remaining}). Stopping replay."
            )
            logger.error(msg)
            if on_corruption is not None:
                on_corruption(msg)
            break

        data = stream.read(data_len)
        if len(data) < data_len:
            msg = f"Incomplete payload in {path_label}: expected {data_len}, got {len(data)}."
            logger.warning(msg)
            if on_corruption is not None:
                on_corruption(msg)
            break

        footer = stream.read(4)
        if len(footer) < 4:
            msg = f"Incomplete CRC32 footer found in {path_label}. Safe truncation applied."
            logger.warning(msg)
            if on_corruption is not None:
                on_corruption(msg)
            break

        expected_crc = struct.unpack("<I", footer)[0]
        actual_crc = zlib.crc32(data) & 0xFFFFFFFF
        if expected_crc != actual_crc:
            msg = f"CRC32 mismatch detected in {path_label}! Dropping corrupted record and stopping replay."
            logger.error(msg)
            if on_corruption is not None:
                on_corruption(msg)
            break

        yield data


class TransactionLogger:
    def __init__(self, log_path: str = "./file/user_data/pending_ops.bin"):
        self.log_path = log_path
        self._lock = threading.RLock()
        self._batch_depth = 0
        self._batch_buffer = bytearray()
        self.last_replay_count = 0
        self.last_replay_had_corruption = False
        os.makedirs(os.path.dirname(self.log_path), exist_ok=True)

    @contextlib.contextmanager
    def batch(self):
        """Buffer WAL appends in memory and flush once with a single fsync on clean exit."""
        with self._lock:
            mark = len(self._batch_buffer)
            self._batch_depth += 1
        failed = False
        try:
            yield
        except BaseException:
            failed = True
            with self._lock:
                del self._batch_buffer[mark:]
            raise
        finally:
            with self._lock:
                if self._batch_depth > 0:
                    self._batch_depth -= 1
                if not failed and self._batch_depth == 0 and self._batch_buffer:
                    self.flush_batch()

    def flush_batch(self):
        """Flush buffered WAL records to disk in a single write and fsync."""
        with self._lock:
            if not self._batch_buffer:
                return
            payload = bytes(self._batch_buffer)
            try:
                with open(self.log_path, "ab") as f:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())
                self._batch_buffer.clear()
            except Exception as e:
                self._batch_buffer.clear()
                logger.error(f"Batch log flush failed: {e}")
                raise

    def append(self, sql: str, params: Tuple[Any, ...]):
        """Writes SQL command securely with length header and CRC32."""
        try:
            data = _encode_record(sql, params)
            data_len = len(data)
            crc = zlib.crc32(data) & 0xFFFFFFFF

            # Format: <I (length 4 bytes) + data + <I (crc 4 bytes)
            header = struct.pack("<I", data_len)
            footer = struct.pack("<I", crc)
            frame = header + data + footer

            with self._lock:
                if self._batch_depth > 0:
                    self._batch_buffer.extend(frame)
                    return

                with open(self.log_path, "ab") as f:
                    f.write(frame)
                    f.flush()
                    os.fsync(f.fileno())  # Force write to physical disk
        except Exception as e:
            logger.error(f"Log append failed: {e}")
            raise  # Ensure caller (DB Handler) knows the write failed

    def rotate(self, epoch: int | None = None):
        """Atomic log rotation: append to .bak, tag optional snapshot epoch, then truncate via os.replace."""
        with self._lock:
            if self._batch_buffer:
                self.flush_batch()
            bak_path = self.log_path + ".bak"
            if os.path.exists(self.log_path):
                try:
                    if os.path.getsize(self.log_path) > 0:
                        with open(self.log_path, "rb") as src, open(bak_path, "ab") as dst:
                            shutil.copyfileobj(src, dst, length=65536)
                            dst.flush()
                            os.fsync(dst.fileno())

                        tmp_path = self.log_path + ".tmp"
                        with open(tmp_path, "wb") as f:
                            f.flush()
                            os.fsync(f.fileno())
                        os.replace(tmp_path, self.log_path)
                except OSError as e:
                    logger.error(f"Log rotation failed: {e}")
                    raise

            if epoch is not None and os.path.exists(bak_path) and os.path.getsize(bak_path) > 0:
                epoch_path = self.log_path + ".bak.epoch"
                epoch_tmp = epoch_path + ".tmp"
                try:
                    with open(epoch_tmp, "w", encoding="ascii") as ef:
                        ef.write(str(int(epoch)))
                        ef.flush()
                        os.fsync(ef.fileno())
                    os.replace(epoch_tmp, epoch_path)
                except OSError as e:
                    logger.error(f"Failed recording WAL backup epoch: {e}")
                    raise

    def replay(self, conn: sqlite3.Connection):
        """Replays the transaction log to the in-memory database, skipping .bak already included in snapshot."""
        with self._lock:
            self.last_replay_count = 0
            self.last_replay_had_corruption = False

            bak_path = self.log_path + ".bak"
            bak_epoch_path = self.log_path + ".bak.epoch"
            skip_bak = False

            if os.path.exists(bak_epoch_path):
                try:
                    with open(bak_epoch_path, "r", encoding="ascii") as ef:
                        bak_epoch = int(ef.read().strip())
                    row = conn.execute("PRAGMA user_version").fetchone()
                    db_epoch = int(row[0]) if row else 0
                    if bak_epoch <= db_epoch:
                        skip_bak = True
                        logger.info(
                            "Skipping WAL backup replay: snapshot epoch %d already supersedes .bak epoch %d.",
                            db_epoch,
                            bak_epoch,
                        )
                except (OSError, ValueError) as exc:
                    logger.warning(f"Failed inspecting WAL backup epoch ({bak_epoch_path}): {exc}")

            if skip_bak:
                for stale_path in (bak_path, bak_epoch_path):
                    if os.path.exists(stale_path):
                        try:
                            os.remove(stale_path)
                        except OSError as rm_err:
                            logger.warning(f"Failed removing superseded WAL backup {stale_path}: {rm_err}")
            else:
                self._replay_file(conn, bak_path)

            self._replay_file(conn, self.log_path)

    def quarantine_corrupt_logs(self) -> None:
        """Quarantine corrupted WAL files aside so subsequent startups do not repeatedly replay damaged frames."""
        ts = int(time.time())
        with self._lock:
            self._batch_buffer.clear()
            for candidate in (self.log_path + ".bak", self.log_path + ".bak.epoch", self.log_path):
                if os.path.exists(candidate):
                    quarantined = f"{candidate}.corrupt.{ts}"
                    try:
                        os.replace(candidate, quarantined)
                        logger.warning("Quarantined corrupt WAL file '%s' -> '%s'", candidate, quarantined)
                    except OSError:
                        try:
                            os.remove(candidate)
                        except OSError as rm_err:
                            logger.warning("Failed to remove corrupt WAL file '%s': %s", candidate, rm_err)

    def _replay_file(self, conn: sqlite3.Connection, path: str):
        if not os.path.exists(path):
            return

        logger.info(f"Replaying transactions from {path}...")
        count = 0

        def _mark_corrupt(_reason: str) -> None:
            self.last_replay_had_corruption = True

        try:
            file_size = os.path.getsize(path)
            with open(path, "rb") as f, conn:
                for data in _iter_valid_wal_frames(f, file_size, on_corruption=_mark_corrupt, path_label=path):
                    try:
                        sql, params = _decode_record(data)
                        conn.execute(sql, params)
                        count += 1
                    except sqlite3.IntegrityError as integrity_err:
                        # Skip already-present/conflicting rows cleanly so later un-synced mutations still replay.
                        logger.warning(f"Skipping conflicting/already-applied WAL record in {path}: {integrity_err}")
                        continue
                    except Exception as parse_err:
                        self.last_replay_had_corruption = True
                        logger.error(f"Failed to parse or execute healthy record: {parse_err}")
                        break

            self.last_replay_count += count
            logger.info(f"Successfully replayed {count} healthy transactions from {path}.")
        except Exception as e:
            self.last_replay_had_corruption = True
            logger.error(f"Replay from {path} encountered an unexpected error: {e}")

    def has_pending_ops(self) -> bool:
        """Return True if buffered or persisted un-synced WAL operations exist on disk."""
        with self._lock:
            if self._batch_buffer:
                return True
            for candidate in (self.log_path, self.log_path + ".bak"):
                try:
                    if os.path.exists(candidate) and os.path.getsize(candidate) > 0:
                        return True
                except OSError:
                    return True
            return False

    @property
    def conflict_marker_path(self) -> str:
        """Return the sidecar marker path written when a remote snapshot conflict is detected."""
        return self.log_path + ".conflict"

    def mark_conflict(self, reason: str = "") -> None:
        """Atomically record a remote conflict marker so next startup quarantines conflicting WAL."""
        marker_path = self.conflict_marker_path
        tmp_path = marker_path + ".tmp"
        with self._lock:
            try:
                os.makedirs(os.path.dirname(marker_path), exist_ok=True)
                payload = json.dumps({"reason": reason, "timestamp": time.time()}, ensure_ascii=False)
                with open(tmp_path, "w", encoding="utf-8") as mf:
                    mf.write(payload)
                    mf.flush()
                    os.fsync(mf.fileno())
                os.replace(tmp_path, marker_path)
            except OSError as exc:
                logger.warning("Failed writing WAL conflict marker '%s': %s", marker_path, exc)

    def has_conflict_marker(self) -> bool:
        """Return True when a prior session flagged a remote snapshot conflict."""
        return os.path.exists(self.conflict_marker_path)

    def quarantine_conflict_logs(self) -> bool:
        """Quarantine WAL files from a conflicted session instead of replaying colliding PKs."""
        ts = int(time.time())
        moved_any = False
        with self._lock:
            self._batch_buffer.clear()
            for candidate in (
                self.log_path + ".bak",
                self.log_path + ".bak.epoch",
                self.log_path,
                self.conflict_marker_path,
            ):
                if os.path.exists(candidate):
                    quarantined = f"{candidate}.conflict.{ts}"
                    try:
                        os.replace(candidate, quarantined)
                        moved_any = True
                        logger.warning("Quarantined conflicted WAL file '%s' -> '%s'", candidate, quarantined)
                    except OSError:
                        try:
                            os.remove(candidate)
                            moved_any = True
                        except OSError as rm_err:
                            logger.warning("Failed to remove conflicted WAL file '%s': %s", candidate, rm_err)
        return moved_any

    def reset_logs(self) -> None:
        """Clear in-memory batch buffer and delete both active and backup WAL files (e.g. on logout)."""
        with self._lock:
            self._batch_buffer.clear()
            self._batch_depth = 0
            for candidate in (
                self.log_path,
                self.log_path + ".bak",
                self.log_path + ".bak.epoch",
                self.log_path + ".bak.epoch.tmp",
                self.log_path + ".tmp",
                self.conflict_marker_path,
                self.conflict_marker_path + ".tmp",
            ):
                if os.path.exists(candidate):
                    try:
                        os.remove(candidate)
                    except OSError as e:
                        logger.warning(f"Failed to remove WAL file {candidate}: {e}")

    def clear(self):
        """Clears backup log and epoch marker after successful cloud sync."""
        with self._lock:
            for candidate in (self.log_path + ".bak", self.log_path + ".bak.epoch"):
                if os.path.exists(candidate):
                    try:
                        os.remove(candidate)
                        logger.debug("Cleared WAL backup artifact: %s", candidate)
                    except OSError as e:
                        logger.error(f"Failed to clear backup log {candidate}: {e}")
