"""Pure-function binary codec for TDDB v1 page-level SQLite snapshots and captions."""

from dataclasses import dataclass
import gzip
import hashlib
import re
import secrets
import struct
from typing import Optional, Sequence

TDDB_MAGIC: bytes = b"TDDB"
TDDB_FORMAT_VERSION: int = 1

KIND_BASE: int = 1
KIND_DELTA: int = 2
COMPRESSION_GZIP: int = 1

DEFAULT_PAGE_SIZE: int = 4096
PAGE_HASH_SIZE: int = 16
HEADER_SIZE: int = 96
FLAG_CUSTOM_PASSWORD: int = 0x0001

VALID_PAGE_SIZES: frozenset[int] = frozenset({512, 1024, 2048, 4096, 8192, 16384, 32768, 65536})

# Fixed 96-byte big-endian envelope header:
# magic(4) + format_ver(2) + kind(1) + compression(1) + epoch_id(8) + seq(4)
# + page_size(4) + target_pages(4) + flags(4) + prev_sha256(32) + target_sha256(32)
_HEADER_STRUCT = struct.Struct("!4sHBBQIIII32s32s")
_ZERO_SHA256: bytes = b"\x00" * 32
_CAPTION_KV_RE = re.compile(r"\bv=(\d+)\s+k=(base|delta)\s+e=([0-9a-fA-F]{16})\s+s=(\d+)\b(?:\s+p=([01]))?")


@dataclass(frozen=True)
class SnapshotHeader:
    """Validated metadata unpacked from a 96-byte TDDB envelope header."""

    format_ver: int
    kind: int
    compression: int
    epoch_id: int
    seq: int
    page_size: int
    target_pages: int
    flags: int
    prev_sha256: bytes
    target_sha256: bytes


@dataclass(frozen=True)
class ParsedCaption:
    """Untrusted routing metadata parsed from a Telegram snapshot message caption."""

    tag: str
    version: int
    kind: int
    epoch_id: Optional[int]
    seq: int
    is_legacy: bool
    password_protected: bool = False


def generate_epoch_id() -> int:
    """Return a non-zero random 64-bit unsigned epoch identifier."""
    while True:
        epoch_id = secrets.randbits(64)
        if epoch_id >= 1:
            return epoch_id


def is_tddb_envelope(data: bytes | bytearray | memoryview) -> bool:
    """Return True if data begins with the 4-byte TDDB magic prefix."""
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < len(TDDB_MAGIC):
        return False
    return bytes(memoryview(data)[: len(TDDB_MAGIC)]) == TDDB_MAGIC


def _validate_sqlite_buffer(raw_sqlite: bytes, page_size: int) -> None:
    if page_size not in VALID_PAGE_SIZES:
        raise ValueError(f"Unsupported SQLite page size: {page_size}")
    if not isinstance(raw_sqlite, (bytes, bytearray, memoryview)) or len(raw_sqlite) == 0:
        raise ValueError("SQLite snapshot buffer must be non-empty bytes.")
    if len(raw_sqlite) % page_size != 0:
        raise ValueError(f"SQLite snapshot length ({len(raw_sqlite)}) is not a multiple of page_size ({page_size}).")


def compute_page_hashes(raw_sqlite: bytes, page_size: int = DEFAULT_PAGE_SIZE) -> list[bytes]:
    """Compute 16-byte BLAKE2b digests for each fixed-size SQLite page."""
    _validate_sqlite_buffer(raw_sqlite, page_size)
    mv = memoryview(raw_sqlite)
    return [
        hashlib.blake2b(mv[offset : offset + page_size], digest_size=PAGE_HASH_SIZE).digest()
        for offset in range(0, len(mv), page_size)
    ]


def diff_pages(
    prev_hashes: Sequence[bytes],
    raw_sqlite: bytes,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[list[int], list[bytes], list[bytes]]:
    """Compare raw SQLite pages against previous BLAKE2b hashes.

    Returns strictly ascending ``(dirty_indices, dirty_pages, new_hashes)``.
    """
    new_hashes = compute_page_hashes(raw_sqlite, page_size)
    mv = memoryview(raw_sqlite)
    dirty_indices: list[int] = []
    dirty_pages: list[bytes] = []
    prev_len = len(prev_hashes)
    for idx, page_hash in enumerate(new_hashes):
        if idx >= prev_len or prev_hashes[idx] != page_hash:
            start = idx * page_size
            dirty_indices.append(idx)
            dirty_pages.append(bytes(mv[start : start + page_size]))
    return dirty_indices, dirty_pages, new_hashes


def encode_base_envelope(
    raw_sqlite: bytes,
    *,
    epoch_id: int,
    seq: int = 0,
    page_size: int = DEFAULT_PAGE_SIZE,
    compresslevel: int = 3,
    flags: int = 0,
) -> bytes:
    """Wrap a full SQLite image into a TDDB v1 BASE envelope (header + gzip payload)."""
    if not isinstance(epoch_id, int) or isinstance(epoch_id, bool) or epoch_id < 1 or epoch_id > 0xFFFFFFFFFFFFFFFF:
        raise ValueError(f"Invalid epoch_id: {epoch_id}")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0 or seq > 0xFFFFFFFF:
        raise ValueError(f"Invalid seq: {seq}")
    if flags not in (0, FLAG_CUSTOM_PASSWORD):
        raise ValueError(f"Unsupported TDDB flags: {flags}")
    _validate_sqlite_buffer(raw_sqlite, page_size)

    raw_bytes = bytes(raw_sqlite)
    target_pages = len(raw_bytes) // page_size
    target_sha256 = hashlib.sha256(raw_bytes).digest()
    payload = gzip.compress(raw_bytes, compresslevel=compresslevel)
    header = _HEADER_STRUCT.pack(
        TDDB_MAGIC,
        TDDB_FORMAT_VERSION,
        KIND_BASE,
        COMPRESSION_GZIP,
        epoch_id,
        seq,
        page_size,
        target_pages,
        flags,
        _ZERO_SHA256,
        target_sha256,
    )
    return header + payload


def pack_delta_envelope(
    raw_sqlite: bytes,
    *,
    epoch_id: int,
    seq: int,
    prev_sha256: bytes,
    dirty_indices: Sequence[int],
    dirty_pages: Sequence[bytes],
    target_pages: int,
    page_size: int = DEFAULT_PAGE_SIZE,
    compresslevel: int = 3,
    flags: int = 0,
) -> bytes:
    """Pack pre-diffed dirty pages into a TDDB v1 DELTA envelope without re-hashing pages."""
    if not isinstance(epoch_id, int) or isinstance(epoch_id, bool) or epoch_id < 1 or epoch_id > 0xFFFFFFFFFFFFFFFF:
        raise ValueError(f"Invalid epoch_id: {epoch_id}")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1 or seq > 0xFFFFFFFF:
        raise ValueError(f"Invalid delta seq: {seq}")
    if flags not in (0, FLAG_CUSTOM_PASSWORD):
        raise ValueError(f"Unsupported TDDB flags: {flags}")
    if not isinstance(prev_sha256, (bytes, bytearray)) or len(prev_sha256) != 32:
        raise ValueError("prev_sha256 must be exactly 32 bytes.")
    if len(dirty_indices) != len(dirty_pages):
        raise ValueError("dirty_indices and dirty_pages lengths must match.")
    _validate_sqlite_buffer(raw_sqlite, page_size)

    dirty_count = len(dirty_indices)
    parts: list[bytes] = [struct.pack("!I", dirty_count)]
    if dirty_count > 0:
        parts.append(struct.pack(f"!{dirty_count}I", *dirty_indices))
        parts.extend(dirty_pages)
    delta_raw = b"".join(parts)
    payload = gzip.compress(delta_raw, compresslevel=compresslevel)

    raw_bytes = bytes(raw_sqlite)
    target_sha256 = hashlib.sha256(raw_bytes).digest()
    header = _HEADER_STRUCT.pack(
        TDDB_MAGIC,
        TDDB_FORMAT_VERSION,
        KIND_DELTA,
        COMPRESSION_GZIP,
        epoch_id,
        seq,
        page_size,
        target_pages,
        flags,
        bytes(prev_sha256),
        target_sha256,
    )
    return header + payload


def encode_delta_envelope(
    raw_sqlite: bytes,
    *,
    epoch_id: int,
    seq: int,
    prev_sha256: bytes,
    prev_page_hashes: Sequence[bytes],
    page_size: int = DEFAULT_PAGE_SIZE,
    compresslevel: int = 3,
    flags: int = 0,
) -> tuple[bytes, int, list[bytes]]:
    """Encode dirty pages relative to ``prev_page_hashes`` into a TDDB v1 DELTA envelope.

    Returns ``(envelope_bytes, dirty_count, new_page_hashes)``.
    """
    _validate_sqlite_buffer(raw_sqlite, page_size)
    dirty_indices, dirty_pages, new_hashes = diff_pages(prev_page_hashes, raw_sqlite, page_size)
    envelope = pack_delta_envelope(
        raw_sqlite,
        epoch_id=epoch_id,
        seq=seq,
        prev_sha256=prev_sha256,
        dirty_indices=dirty_indices,
        dirty_pages=dirty_pages,
        target_pages=len(new_hashes),
        page_size=page_size,
        compresslevel=compresslevel,
        flags=flags,
    )
    return envelope, len(dirty_indices), new_hashes


def parse_envelope_header(envelope: bytes) -> tuple[SnapshotHeader, bytes]:
    """Validate and unpack the fixed 96-byte TDDB header, returning ``(header, payload)``."""
    if not isinstance(envelope, (bytes, bytearray, memoryview)) or len(envelope) < HEADER_SIZE:
        raise ValueError("TDDB envelope is shorter than 96-byte header.")
    mv = memoryview(envelope)
    (
        magic,
        format_ver,
        kind,
        compression,
        epoch_id,
        seq,
        page_size,
        target_pages,
        flags,
        prev_sha256,
        target_sha256,
    ) = _HEADER_STRUCT.unpack_from(mv, 0)
    if magic != TDDB_MAGIC:
        raise ValueError("Invalid TDDB magic header.")
    if format_ver != TDDB_FORMAT_VERSION:
        raise ValueError(f"Unsupported TDDB format version: {format_ver}")
    if kind not in (KIND_BASE, KIND_DELTA):
        raise ValueError(f"Invalid TDDB envelope kind: {kind}")
    if compression != COMPRESSION_GZIP:
        raise ValueError(f"Unsupported TDDB compression: {compression}")
    if page_size not in VALID_PAGE_SIZES:
        raise ValueError(f"Unsupported TDDB page size: {page_size}")
    if target_pages < 1:
        raise ValueError(f"Invalid TDDB target_pages: {target_pages}")
    if flags not in (0, FLAG_CUSTOM_PASSWORD):
        raise ValueError(f"Unsupported TDDB flags: {flags}")
    if epoch_id < 1:
        raise ValueError(f"Invalid TDDB epoch_id: {epoch_id}")

    header = SnapshotHeader(
        format_ver=format_ver,
        kind=kind,
        compression=compression,
        epoch_id=epoch_id,
        seq=seq,
        page_size=page_size,
        target_pages=target_pages,
        flags=flags,
        prev_sha256=prev_sha256,
        target_sha256=target_sha256,
    )
    return header, bytes(mv[HEADER_SIZE:])


def decode_base_envelope(envelope: bytes, *, require_seq_zero: bool = True) -> tuple[SnapshotHeader, bytes]:
    """Decode and SHA-256 verify a TDDB v1 BASE envelope."""
    header, payload = parse_envelope_header(envelope)
    if header.kind != KIND_BASE:
        raise ValueError(f"Expected TDDB BASE envelope, got kind={header.kind}.")
    if require_seq_zero and header.seq != 0:
        raise ValueError(f"Cloud TDDB BASE envelope must have seq=0, got seq={header.seq}.")
    if header.prev_sha256 != _ZERO_SHA256:
        raise ValueError("TDDB BASE envelope must have zeroed prev_sha256.")

    raw_sqlite = gzip.decompress(payload)
    expected_len = header.target_pages * header.page_size
    if len(raw_sqlite) != expected_len:
        raise ValueError(f"TDDB BASE payload length mismatch: expected {expected_len}, got {len(raw_sqlite)}.")
    if hashlib.sha256(raw_sqlite).digest() != header.target_sha256:
        raise ValueError("TDDB BASE SHA-256 verification failed.")
    return header, raw_sqlite


def apply_delta_envelope(
    base_sqlite: bytes,
    envelope: bytes,
    *,
    expected_epoch_id: Optional[int] = None,
    expected_seq: Optional[int] = None,
) -> tuple[SnapshotHeader, bytes]:
    """Apply a TDDB v1 DELTA envelope onto ``base_sqlite`` and verify target SHA-256."""
    header, payload = parse_envelope_header(envelope)
    if header.kind != KIND_DELTA:
        raise ValueError(f"Expected TDDB DELTA envelope, got kind={header.kind}.")
    if header.seq < 1:
        raise ValueError(f"TDDB DELTA envelope must have seq >= 1, got seq={header.seq}.")
    if expected_epoch_id is not None and header.epoch_id != expected_epoch_id:
        raise ValueError(f"TDDB DELTA epoch mismatch: expected {expected_epoch_id}, got {header.epoch_id}.")
    if expected_seq is not None and header.seq != expected_seq:
        raise ValueError(f"TDDB DELTA seq mismatch: expected {expected_seq}, got {header.seq}.")

    _validate_sqlite_buffer(base_sqlite, header.page_size)
    if hashlib.sha256(base_sqlite).digest() != header.prev_sha256:
        raise ValueError("TDDB DELTA prev_sha256 mismatch.")

    delta_raw = gzip.decompress(payload)
    if len(delta_raw) < 4:
        raise ValueError("TDDB DELTA payload truncated before dirty_count.")
    dirty_count = struct.unpack_from("!I", delta_raw, 0)[0]
    expected_delta_len = 4 + (4 * dirty_count) + (header.page_size * dirty_count)
    if len(delta_raw) != expected_delta_len:
        raise ValueError(f"TDDB DELTA payload length mismatch: expected {expected_delta_len}, got {len(delta_raw)}.")

    page_indices: tuple[int, ...] = ()
    if dirty_count > 0:
        page_indices = struct.unpack_from(f"!{dirty_count}I", delta_raw, 4)
        prev_idx = -1
        for page_idx in page_indices:
            if page_idx <= prev_idx:
                raise ValueError("TDDB DELTA page indices must be strictly ascending without duplicates.")
            if page_idx >= header.target_pages:
                raise ValueError(
                    f"TDDB DELTA page index {page_idx} out of range for target_pages={header.target_pages}."
                )
            prev_idx = page_idx

    target_size = header.target_pages * header.page_size
    base_len = len(base_sqlite)
    if target_size <= base_len:
        result = bytearray(memoryview(base_sqlite)[:target_size])
    else:
        result = bytearray(target_size)
        result[:base_len] = base_sqlite

    pages_offset = 4 + (4 * dirty_count)
    page_size = header.page_size
    delta_mv = memoryview(delta_raw)
    for i, page_idx in enumerate(page_indices):
        src_start = pages_offset + (i * page_size)
        dst_start = page_idx * page_size
        result[dst_start : dst_start + page_size] = delta_mv[src_start : src_start + page_size]

    rebuilt = bytes(result)
    if hashlib.sha256(rebuilt).digest() != header.target_sha256:
        raise ValueError("TDDB DELTA target_sha256 verification failed.")
    return header, rebuilt


def format_snapshot_caption(
    tag: str,
    *,
    kind: int,
    epoch_id: int,
    seq: int,
    password_protected: bool = False,
) -> str:
    """Build an untrusted privacy-free Telegram caption for snapshot routing."""
    if kind not in (KIND_BASE, KIND_DELTA):
        raise ValueError(f"Invalid snapshot kind for caption: {kind}")
    kind_label = "base" if kind == KIND_BASE else "delta"
    caption = f"{tag} v={TDDB_FORMAT_VERSION} k={kind_label} e={epoch_id:016x} s={seq}"
    if password_protected:
        caption += " p=1"
    return caption


def parse_snapshot_caption(
    text: Optional[str],
    *,
    base_tag: str,
    delta_tag: str,
) -> Optional[ParsedCaption]:
    """Parse TDDB routing tokens from a caption, or recognize legacy untagged snapshots."""
    if not text:
        return None
    raw = str(text)
    matched_tag: Optional[str] = None
    if delta_tag and delta_tag in raw:
        matched_tag = delta_tag
    elif base_tag and base_tag in raw:
        matched_tag = base_tag
    else:
        return None

    match = _CAPTION_KV_RE.search(raw)
    if match:
        version = int(match.group(1))
        kind_label = match.group(2)
        epoch_id = int(match.group(3), 16)
        seq = int(match.group(4))
        kind = KIND_BASE if kind_label == "base" else KIND_DELTA
        if version == TDDB_FORMAT_VERSION and epoch_id >= 1:
            return ParsedCaption(
                tag=matched_tag,
                version=version,
                kind=kind,
                epoch_id=epoch_id,
                seq=seq,
                is_legacy=False,
                password_protected=(match.group(5) == "1"),
            )

    if matched_tag == base_tag:
        return ParsedCaption(
            tag=base_tag,
            version=0,
            kind=KIND_BASE,
            epoch_id=None,
            seq=0,
            is_legacy=True,
        )
    return None
