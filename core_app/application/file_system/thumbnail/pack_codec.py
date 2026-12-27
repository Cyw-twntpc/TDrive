"""Immutable binary thumbnail pack codec (TDTP format) and WebP thumbnail validation."""

import io
import struct
from dataclasses import dataclass
from typing import Mapping, Optional

from core_app.core import crypto_handler

PACK_MAGIC: bytes = b"TDTP"
PACK_FORMAT_VERSION: int = 1
MAX_PACK_BYTES: int = 1 * 1024 * 1024
PACK_HEADER_STRUCT = struct.Struct("<4sHHI")
PACK_DIR_ENTRY_STRUCT = struct.Struct("<QII")

_HEADER_SIZE = PACK_HEADER_STRUCT.size
_DIR_ENTRY_SIZE = PACK_DIR_ENTRY_STRUCT.size


@dataclass(frozen=True)
class PackEntrySpan:
    """Location of a single raw thumbnail blob inside a pack payload."""

    file_id: int
    offset: int
    length: int


@dataclass(frozen=True)
class BuiltPack:
    """Serialized immutable thumbnail pack and its per-file byte spans."""

    payload: bytes
    pack_hash: str
    spans: dict[int, PackEntrySpan]
    total_entries: int
    total_bytes: int


def _validate_entries(entries: Mapping[int, bytes]) -> list[tuple[int, bytes]]:
    """Validate entries and return them sorted by file_id ascending."""
    if not isinstance(entries, Mapping) or not entries:
        raise ValueError("Thumbnail pack requires at least one entry.")
    normalized: list[tuple[int, bytes]] = []
    for raw_file_id, blob in entries.items():
        if isinstance(raw_file_id, bool) or not isinstance(raw_file_id, int) or raw_file_id <= 0:
            raise ValueError(f"Invalid thumbnail pack file_id: {raw_file_id!r}")
        if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) == 0:
            raise ValueError(f"Thumbnail pack entry {raw_file_id} must be non-empty bytes.")
        normalized.append((raw_file_id, bytes(blob)))
    normalized.sort(key=lambda item: item[0])
    return normalized


def _build_pack(validated_entries: list[tuple[int, bytes]]) -> BuiltPack:
    """Serialize already-validated, sorted entries into one TDTP binary pack."""
    entry_count = len(validated_entries)
    data_start = _HEADER_SIZE + _DIR_ENTRY_SIZE * entry_count
    offset = data_start
    directory = bytearray()
    body_parts: list[bytes] = []
    spans: dict[int, PackEntrySpan] = {}
    for file_id, blob in validated_entries:
        length = len(blob)
        directory += PACK_DIR_ENTRY_STRUCT.pack(file_id, offset, length)
        spans[file_id] = PackEntrySpan(file_id=file_id, offset=offset, length=length)
        body_parts.append(blob)
        offset += length
    header = PACK_HEADER_STRUCT.pack(PACK_MAGIC, PACK_FORMAT_VERSION, 0, entry_count)
    payload = header + bytes(directory) + b"".join(body_parts)
    return BuiltPack(
        payload=payload,
        pack_hash=crypto_handler.hash_bytes(payload),
        spans=spans,
        total_entries=entry_count,
        total_bytes=len(payload),
    )


def encode_pack(entries: Mapping[int, bytes]) -> BuiltPack:
    """Encode entries into a single immutable TDTP pack (no size limit enforced)."""
    validated = _validate_entries(entries)
    return _build_pack(validated)


def slice_packs(entries: Mapping[int, bytes], max_pack_bytes: int = MAX_PACK_BYTES) -> list[BuiltPack]:
    """Deterministically split entries into TDTP packs of at most max_pack_bytes."""
    if not entries:
        return []
    if isinstance(max_pack_bytes, bool) or not isinstance(max_pack_bytes, int) or max_pack_bytes <= 0:
        raise ValueError("max_pack_bytes must be a positive integer.")
    validated = _validate_entries(entries)
    min_single_bytes = _HEADER_SIZE + _DIR_ENTRY_SIZE
    if max_pack_bytes < min_single_bytes:
        raise ValueError("max_pack_bytes is too small to hold a pack header and directory entry.")

    packs: list[BuiltPack] = []
    current: list[tuple[int, bytes]] = []
    current_size = _HEADER_SIZE

    def _flush() -> None:
        nonlocal current, current_size
        if current:
            packs.append(_build_pack(current))
            current = []
            current_size = _HEADER_SIZE

    for file_id, blob in validated:
        entry_cost = _DIR_ENTRY_SIZE + len(blob)
        if current and current_size + entry_cost > max_pack_bytes:
            _flush()
        current.append((file_id, blob))
        current_size += entry_cost
        # A single entry larger than the limit still occupies its own pack.
        if current_size > max_pack_bytes:
            _flush()
    _flush()
    return packs


def decode_pack_directory(payload: bytes) -> dict[int, PackEntrySpan]:
    """Parse and validate a TDTP header/directory, returning spans keyed by file_id."""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ValueError("Pack payload must be bytes.")
    payload_bytes = bytes(payload)
    if len(payload_bytes) < _HEADER_SIZE:
        raise ValueError("Pack payload is truncated before the header.")
    magic, version, _flags, entry_count = PACK_HEADER_STRUCT.unpack_from(payload_bytes, 0)
    if magic != PACK_MAGIC:
        raise ValueError("Invalid thumbnail pack magic.")
    if version != PACK_FORMAT_VERSION:
        raise ValueError(f"Unsupported thumbnail pack version: {version}")
    data_start = _HEADER_SIZE + _DIR_ENTRY_SIZE * entry_count
    if data_start > len(payload_bytes):
        raise ValueError("Pack payload is truncated before the directory end.")
    spans: dict[int, PackEntrySpan] = {}
    prev_end = data_start
    for index in range(entry_count):
        pos = _HEADER_SIZE + index * _DIR_ENTRY_SIZE
        file_id, offset, length = PACK_DIR_ENTRY_STRUCT.unpack_from(payload_bytes, pos)
        if file_id <= 0:
            raise ValueError(f"Invalid file_id in pack directory: {file_id}")
        if file_id in spans:
            raise ValueError(f"Duplicate file_id in pack directory: {file_id}")
        if length <= 0:
            raise ValueError(f"Invalid entry length for file_id {file_id}: {length}")
        if offset < data_start or offset + length > len(payload_bytes):
            raise ValueError(f"Pack entry {file_id} is outside payload bounds.")
        if offset < prev_end:
            raise ValueError(f"Pack entry {file_id} overlaps or is out of order.")
        prev_end = offset + length
        spans[file_id] = PackEntrySpan(file_id=file_id, offset=offset, length=length)
    return spans


def extract_pack_slice(payload: bytes, offset: int, length: int) -> bytes:
    """Extract a bounded byte slice from a pack payload."""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ValueError("Pack payload must be bytes.")
    payload_bytes = bytes(payload)
    if (
        isinstance(offset, bool)
        or isinstance(length, bool)
        or not isinstance(offset, int)
        or not isinstance(length, int)
    ):
        raise ValueError("Pack slice offset/length must be integers.")
    if offset < 0 or length <= 0 or offset + length > len(payload_bytes):
        raise ValueError("Pack slice is outside payload bounds.")
    return payload_bytes[offset:offset + length]


def decode_pack_all(payload: bytes) -> dict[int, bytes]:
    """Decode all entries of a TDTP pack into {file_id: raw_bytes}."""
    payload_bytes = bytes(payload)
    spans = decode_pack_directory(payload_bytes)
    return {
        file_id: payload_bytes[span.offset:span.offset + span.length]
        for file_id, span in spans.items()
    }


def validate_thumbnail_bytes(data: bytes) -> bool:
    """Verify thumbnail bytes have WebP/JPEG magic and decode cleanly with Pillow."""
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) == 0:
        return False
    raw = bytes(data)
    has_webp_magic = len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    has_jpeg_magic = raw[:3] == b"\xff\xd8\xff"
    if not (has_webp_magic or has_jpeg_magic):
        return False
    try:
        from PIL import Image

        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
        return True
    except Exception:
        return False


def classify_media_decode_failure(
    raw_prefix: bytes,
    ext: str,
    exc: Optional[BaseException] = None,
) -> bool:
    """Return True when bytes positively identify terminal non-media (disguised extension)."""
    del ext
    if not raw_prefix:
        return False
    raw = bytes(raw_prefix)
    try:
        from PIL import UnidentifiedImageError

        if isinstance(exc, UnidentifiedImageError):
            return True
    except Exception:
        pass

    if raw.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        return True
    if raw.startswith(b"%PDF-"):
        return True
    if raw.startswith(b"\x7fELF"):
        return True
    if raw.startswith(b"MZ"):
        return True

    if b"\x00" not in raw:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return False
        if text and all(ch.isprintable() or ch in "\r\n\t" for ch in text):
            return True
    return False
