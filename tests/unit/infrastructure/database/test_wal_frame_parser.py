"""Pure in-memory unit tests for TransactionLogger WAL frame decoding."""

import io
import struct
import zlib

import pytest

from core_app.infrastructure.database.main_db.transaction_logger import (
    MAX_WAL_RECORD_BYTES,
    _iter_valid_wal_frames,
)


pytestmark = pytest.mark.unit


def _make_frame(payload: bytes) -> bytes:
    crc = zlib.crc32(payload) & 0xFFFFFFFF
    return struct.pack("<I", len(payload)) + payload + struct.pack("<I", crc)


def test_valid_frames_and_empty_stream():
    corruptions = []
    assert list(_iter_valid_wal_frames(io.BytesIO(b""), 0, on_corruption=corruptions.append)) == []
    assert corruptions == []

    data = _make_frame(b"first") + _make_frame(b"second-payload")
    frames = list(_iter_valid_wal_frames(io.BytesIO(data), len(data), on_corruption=corruptions.append))
    assert frames == [b"first", b"second-payload"]
    assert corruptions == []


@pytest.mark.parametrize(
    "bad_tail",
    [
        b"\x01\x02",  # truncated length header (< 4 bytes)
        struct.pack("<I", 0),  # zero data_len
        struct.pack("<I", MAX_WAL_RECORD_BYTES + 1),  # exceeds MAX_WAL_RECORD_BYTES
        struct.pack("<I", 100) + b"short",  # (data_len + 4) > remaining
        struct.pack("<I", 5) + b"abc",  # truncated payload
        struct.pack("<I", 5) + b"abcde" + b"\x00\x01",  # truncated CRC footer
        struct.pack("<I", 5) + b"abcde" + struct.pack("<I", 0xDEADBEEF),  # CRC mismatch
    ],
)
def test_corrupt_tail_stops_after_healthy_prefix(bad_tail):
    healthy = _make_frame(b"ok-frame")
    blob = healthy + bad_tail
    corruptions = []
    frames = list(_iter_valid_wal_frames(io.BytesIO(blob), len(blob), on_corruption=corruptions.append))
    assert frames == [b"ok-frame"]
    assert len(corruptions) == 1


@pytest.mark.parametrize(
    "bad_tail",
    [
        struct.pack("<I", 5) + b"abc",  # truncated payload when reported file_size allows the length check
        struct.pack("<I", 5) + b"abcde" + b"\x00\x01",  # truncated CRC footer when reported file_size allows it
    ],
)
def test_corrupt_truncated_payload_and_footer_branches(bad_tail):
    healthy = _make_frame(b"ok-frame")
    blob = healthy + bad_tail
    corruptions = []
    frames = list(_iter_valid_wal_frames(io.BytesIO(blob), len(blob) + 64, on_corruption=corruptions.append))
    assert frames == [b"ok-frame"]
    assert len(corruptions) == 1
