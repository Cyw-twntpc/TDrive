"""Unit tests for the pure TDDB v1 binary snapshot codec and caption helpers."""

import gzip
import hashlib
import sqlite3
import struct

import pytest

from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.telegram.snapshot_codec import (
    COMPRESSION_GZIP,
    DEFAULT_PAGE_SIZE,
    HEADER_SIZE,
    KIND_BASE,
    KIND_DELTA,
    TDDB_FORMAT_VERSION,
    TDDB_MAGIC,
    apply_delta_envelope,
    compute_page_hashes,
    decode_base_envelope,
    diff_pages,
    encode_base_envelope,
    encode_delta_envelope,
    format_snapshot_caption,
    generate_epoch_id,
    is_tddb_envelope,
    pack_delta_envelope,
    parse_envelope_header,
    parse_snapshot_caption,
)


def _make_pages(count: int, seed: int = 0, page_size: int = DEFAULT_PAGE_SIZE) -> bytes:
    chunks = []
    for idx in range(count):
        tag = f"p{idx:04d}-s{seed:04d}:".encode("ascii")
        chunks.append((tag * ((page_size // len(tag)) + 1))[:page_size])
    return b"".join(chunks)


def _build_header(
    *,
    magic: bytes = TDDB_MAGIC,
    format_ver: int = TDDB_FORMAT_VERSION,
    kind: int = KIND_BASE,
    compression: int = COMPRESSION_GZIP,
    epoch_id: int = 1,
    seq: int = 0,
    page_size: int = DEFAULT_PAGE_SIZE,
    target_pages: int = 1,
    flags: int = 0,
    prev_sha256: bytes = b"\x00" * 32,
    target_sha256: bytes = b"\x00" * 32,
) -> bytes:
    return struct.pack(
        "!4sHBBQIIII32s32s",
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
    )


class TestSnapshotCodecRoundTrip:
    def test_base_envelope_roundtrip_and_header_size(self):
        epoch_id = generate_epoch_id()
        raw = _make_pages(4, seed=1)
        envelope = encode_base_envelope(raw, epoch_id=epoch_id)

        assert is_tddb_envelope(envelope) is True
        assert not is_tddb_envelope(b"not-tddb")
        assert not is_tddb_envelope(b"TD")

        header, decoded = decode_base_envelope(envelope)
        assert header.format_ver == TDDB_FORMAT_VERSION
        assert header.kind == KIND_BASE
        assert header.epoch_id == epoch_id
        assert header.seq == 0
        assert header.page_size == DEFAULT_PAGE_SIZE
        assert header.target_pages == 4
        assert header.target_sha256 == hashlib.sha256(raw).digest()
        assert decoded == raw

    def test_delta_envelope_modify_expand_and_shrink(self):
        epoch_id = 0x123456789ABCDEF0
        base = _make_pages(4, seed=1)
        base_hashes = compute_page_hashes(base)
        base_sha = hashlib.sha256(base).digest()

        # Modify page 2 only
        modified = base[: 2 * DEFAULT_PAGE_SIZE] + _make_pages(1, seed=99) + base[3 * DEFAULT_PAGE_SIZE :]
        delta_env_1, dirty_1, hashes_1 = encode_delta_envelope(
            modified, epoch_id=epoch_id, seq=1, prev_sha256=base_sha, prev_page_hashes=base_hashes
        )
        assert dirty_1 == 1
        hdr_1, rebuilt_1 = apply_delta_envelope(base, delta_env_1, expected_epoch_id=epoch_id, expected_seq=1)
        assert hdr_1.target_pages == 4
        assert rebuilt_1 == modified

        # Expand from 4 pages to 6 pages
        expanded = modified + _make_pages(2, seed=7)
        delta_env_2, dirty_2, hashes_2 = encode_delta_envelope(
            expanded, epoch_id=epoch_id, seq=2, prev_sha256=hdr_1.target_sha256, prev_page_hashes=hashes_1
        )
        assert dirty_2 == 2
        hdr_2, rebuilt_2 = apply_delta_envelope(rebuilt_1, delta_env_2, expected_epoch_id=epoch_id, expected_seq=2)
        assert hdr_2.target_pages == 6
        assert rebuilt_2 == expanded

        # Shrink from 6 pages down to 2 pages (zero dirty pages, truncation only)
        shrunk = expanded[: 2 * DEFAULT_PAGE_SIZE]
        delta_env_3, dirty_3, _hashes_3 = encode_delta_envelope(
            shrunk, epoch_id=epoch_id, seq=3, prev_sha256=hdr_2.target_sha256, prev_page_hashes=hashes_2
        )
        assert dirty_3 == 0
        hdr_3, rebuilt_3 = apply_delta_envelope(rebuilt_2, delta_env_3, expected_epoch_id=epoch_id, expected_seq=3)
        assert hdr_3.target_pages == 2
        assert rebuilt_3 == shrunk

    def test_single_rename_on_main_db_produces_tiny_delta(self, in_memory_db):
        db = in_memory_db.main_db
        file_repo = FileRepository(db)
        conn = db._get_conn()
        root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()[0]
        with db.batch_write():
            for i in range(50):
                file_repo.add_file(
                    root_id,
                    f"report_{i:03d}.txt",
                    1000.0 + i,
                    file_hash=f"{i:064x}",
                    size=512,
                    map_msg_id=(1 << 32) | (i + 1),
                )

        # Verify main schema is free of search_index and triggers
        raw_before = conn.serialize(name="main")
        verify_conn = sqlite3.connect(":memory:")
        try:
            verify_conn.deserialize(raw_before)
            names = [r[0] for r in verify_conn.execute("SELECT name FROM sqlite_master").fetchall()]
            assert not any("search_index" in n for n in names)
        finally:
            verify_conn.close()

        prev_hashes = compute_page_hashes(raw_before)
        prev_sha = hashlib.sha256(raw_before).digest()

        # Perform a single file rename
        target_id = conn.execute("SELECT id FROM file_folder_map WHERE name = 'report_010.txt'").fetchone()[0]
        file_repo.rename_file(target_id, "report_010_renamed.txt")
        raw_after = conn.serialize(name="main")

        delta_env, dirty_count, _new_hashes = encode_delta_envelope(
            raw_after, epoch_id=12345, seq=1, prev_sha256=prev_sha, prev_page_hashes=prev_hashes
        )
        assert 1 <= dirty_count <= 6
        assert len(delta_env) < 10 * 1024

        _hdr, rebuilt = apply_delta_envelope(raw_before, delta_env, expected_epoch_id=12345, expected_seq=1)
        assert rebuilt == raw_after

    def test_diff_pages_handles_dynamic_page_size(self):
        raw_a = _make_pages(3, seed=1, page_size=8192)
        raw_b = raw_a[:8192] + _make_pages(1, seed=2, page_size=8192) + raw_a[16384:]
        hashes_a = compute_page_hashes(raw_a, page_size=8192)
        dirty_indices, dirty_pages, _ = diff_pages(hashes_a, raw_b, page_size=8192)
        assert dirty_indices == [1]
        assert len(dirty_pages) == 1
        assert len(dirty_pages[0]) == 8192

    def test_pack_delta_envelope_matches_encode_delta_envelope_exactly(self):
        base = _make_pages(4, seed=1)
        modified = base[:DEFAULT_PAGE_SIZE] + _make_pages(1, seed=8) + base[2 * DEFAULT_PAGE_SIZE :]
        base_sha = hashlib.sha256(base).digest()
        hashes = compute_page_hashes(base)
        dirty_indices, dirty_pages, new_hashes = diff_pages(hashes, modified)

        packed = pack_delta_envelope(
            modified,
            epoch_id=77,
            seq=1,
            prev_sha256=base_sha,
            dirty_indices=dirty_indices,
            dirty_pages=dirty_pages,
            target_pages=len(new_hashes),
        )
        encoded, dirty_count, _ = encode_delta_envelope(
            modified, epoch_id=77, seq=1, prev_sha256=base_sha, prev_page_hashes=hashes
        )
        assert dirty_count == len(dirty_indices)
        assert packed == encoded
        _hdr, rebuilt = apply_delta_envelope(base, packed, expected_epoch_id=77, expected_seq=1)
        assert rebuilt == modified


class TestSnapshotCodecValidationErrors:
    @pytest.mark.parametrize(
        "bad_envelope",
        [
            b"",
            b"TDDB" + b"\x00" * 10,
            _build_header(magic=b"XXXX"),
            _build_header(format_ver=99),
            _build_header(kind=9),
            _build_header(compression=2),
            _build_header(page_size=3000),
            _build_header(target_pages=0),
            _build_header(flags=2),
            _build_header(epoch_id=0),
        ],
    )
    def test_parse_envelope_header_rejects_corrupt_headers(self, bad_envelope):
        with pytest.raises(ValueError):
            parse_envelope_header(bad_envelope)

    def test_decode_base_rejects_wrong_kind_nonzero_seq_and_tampered_sha(self):
        raw = _make_pages(2, seed=1)
        env_seq1 = encode_base_envelope(raw, epoch_id=42, seq=1)
        with pytest.raises(ValueError, match="seq=0"):
            decode_base_envelope(env_seq1, require_seq_zero=True)
        hdr, decoded = decode_base_envelope(env_seq1, require_seq_zero=False)
        assert hdr.seq == 1
        assert decoded == raw

        # Tamper with target_sha256
        valid = encode_base_envelope(raw, epoch_id=42)
        tampered = valid[:64] + bytes([valid[64] ^ 0xFF]) + valid[65:]
        with pytest.raises(ValueError, match="SHA-256"):
            decode_base_envelope(tampered)

        # Wrong prev_sha256 for base
        bad_prev = _build_header(
            kind=KIND_BASE,
            epoch_id=42,
            target_pages=2,
            prev_sha256=b"\x01" * 32,
            target_sha256=hashlib.sha256(raw).digest(),
        ) + gzip.compress(raw)
        with pytest.raises(ValueError, match="zeroed prev_sha256"):
            decode_base_envelope(bad_prev)

        # Wrong kind (DELTA passed to decode_base)
        delta_env, _, _ = encode_delta_envelope(
            raw, epoch_id=42, seq=1, prev_sha256=hashlib.sha256(raw).digest(), prev_page_hashes=compute_page_hashes(raw)
        )
        with pytest.raises(ValueError, match="Expected TDDB BASE"):
            decode_base_envelope(delta_env)

    def test_apply_delta_rejects_bad_prev_sha_duplicate_unsorted_and_oob_indices(self):
        base = _make_pages(3, seed=1)
        base_sha = hashlib.sha256(base).digest()
        hashes = compute_page_hashes(base)

        # prev_sha256 mismatch
        delta_env, _, _ = encode_delta_envelope(
            base, epoch_id=7, seq=1, prev_sha256=b"\xaa" * 32, prev_page_hashes=hashes
        )
        with pytest.raises(ValueError, match="prev_sha256"):
            apply_delta_envelope(base, delta_env)

        # Expected epoch/seq mismatch
        good_delta, _, _ = encode_delta_envelope(base, epoch_id=7, seq=2, prev_sha256=base_sha, prev_page_hashes=hashes)
        with pytest.raises(ValueError, match="epoch mismatch"):
            apply_delta_envelope(base, good_delta, expected_epoch_id=8)
        with pytest.raises(ValueError, match="seq mismatch"):
            apply_delta_envelope(base, good_delta, expected_seq=1)

        # Duplicate page indices [1, 1]
        dup_payload = gzip.compress(struct.pack("!III", 2, 1, 1) + _make_pages(2, seed=5))
        dup_header = _build_header(
            kind=KIND_DELTA, epoch_id=7, seq=1, target_pages=3, prev_sha256=base_sha, target_sha256=base_sha
        )
        with pytest.raises(ValueError, match="strictly ascending"):
            apply_delta_envelope(base, dup_header + dup_payload)

        # Out-of-bounds page index 5 >= target_pages 3
        oob_payload = gzip.compress(struct.pack("!II", 1, 5) + _make_pages(1, seed=5))
        oob_header = _build_header(
            kind=KIND_DELTA, epoch_id=7, seq=1, target_pages=3, prev_sha256=base_sha, target_sha256=base_sha
        )
        with pytest.raises(ValueError, match="out of range"):
            apply_delta_envelope(base, oob_header + oob_payload)

        # Target SHA-256 mismatch
        bad_target_payload = gzip.compress(struct.pack("!II", 1, 0) + _make_pages(1, seed=9))
        bad_target_header = _build_header(
            kind=KIND_DELTA, epoch_id=7, seq=1, target_pages=3, prev_sha256=base_sha, target_sha256=base_sha
        )
        with pytest.raises(ValueError, match="target_sha256"):
            apply_delta_envelope(base, bad_target_header + bad_target_payload)

        # Truncated delta payload
        trunc_payload = gzip.compress(b"\x00\x01")
        with pytest.raises(ValueError, match="truncated"):
            apply_delta_envelope(base, bad_target_header + trunc_payload)

        assert HEADER_SIZE == 96


class TestSnapshotCaptions:
    def test_format_and_parse_base_delta_and_legacy_captions(self):
        base_tag = "#tdrive_db_snapshot"
        delta_tag = "#tdrive_db_delta"
        epoch = 0x0000ABCDEF012345

        b_cap = format_snapshot_caption(base_tag, kind=KIND_BASE, epoch_id=epoch, seq=0)
        assert b_cap == "#tdrive_db_snapshot v=1 k=base e=0000abcdef012345 s=0"
        parsed_b = parse_snapshot_caption(b_cap, base_tag=base_tag, delta_tag=delta_tag)
        assert parsed_b is not None
        assert parsed_b.is_legacy is False
        assert parsed_b.kind == KIND_BASE
        assert parsed_b.epoch_id == epoch
        assert parsed_b.seq == 0

        d_cap = format_snapshot_caption(delta_tag, kind=KIND_DELTA, epoch_id=epoch, seq=12)
        assert d_cap == "#tdrive_db_delta v=1 k=delta e=0000abcdef012345 s=12"
        parsed_d = parse_snapshot_caption(d_cap, base_tag=base_tag, delta_tag=delta_tag)
        assert parsed_d is not None
        assert parsed_d.is_legacy is False
        assert parsed_d.kind == KIND_DELTA
        assert parsed_d.epoch_id == epoch
        assert parsed_d.seq == 12

        legacy = parse_snapshot_caption("#tdrive_db_snapshot v1", base_tag=base_tag, delta_tag=delta_tag)
        assert legacy is not None
        assert legacy.is_legacy is True
        assert legacy.epoch_id is None

        assert parse_snapshot_caption("random chat text", base_tag=base_tag, delta_tag=delta_tag) is None
        assert parse_snapshot_caption(None, base_tag=base_tag, delta_tag=delta_tag) is None
