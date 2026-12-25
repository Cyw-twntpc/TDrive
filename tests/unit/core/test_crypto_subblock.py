"""Unit tests for 512 KB sub-block framed AES-256-GCM chunk encryption."""

import pytest

from core_app.core import crypto_handler as cr
from core_app.migrations import decrypt_with_migrations


@pytest.fixture
def key() -> bytes:
    return cr.generate_key("subblock-password", "subblock-salt")


@pytest.mark.parametrize(
    "size",
    [
        0,
        1,
        1024,
        cr.SUBBLOCK_PLAINTEXT_SIZE - 1,
        cr.SUBBLOCK_PLAINTEXT_SIZE,
        cr.SUBBLOCK_PLAINTEXT_SIZE + 1,
        8 * 1024 * 1024 - 3,
    ],
)
def test_subblocked_round_trip_and_random_access(key: bytes, size: int):
    plaintext = bytes((i * 31 + 7) % 251 for i in range(size))
    encrypted = cr.encrypt_subblocked(plaintext, key)

    assert cr.is_subblocked_payload(encrypted) is True
    version, block_size, total_size = cr.parse_subblocked_header(encrypted)
    assert version == 1
    assert block_size == cr.SUBBLOCK_PLAINTEXT_SIZE
    assert total_size == size
    assert cr.decrypt(encrypted, key) == plaintext
    assert cr.decrypt_subblocked(encrypted, key) == plaintext

    num_blocks = (size + block_size - 1) // block_size if size > 0 else 0
    for index in range(num_blocks):
        start = index * block_size
        expected = plaintext[start : start + block_size]
        assert cr.decrypt_subblock_at(encrypted, key, index) == expected
    if num_blocks:
        with pytest.raises(ValueError):
            cr.decrypt_subblock_at(encrypted, key, num_blocks)


def test_subblocked_header_and_payload_validation(key: bytes):
    assert cr.is_subblocked_payload(b"") is False
    assert cr.is_subblocked_payload(b"short") is False
    assert cr.is_subblocked_payload(cr.encrypt(b"legacy", key)) is False

    with pytest.raises(ValueError):
        cr.parse_subblocked_header(b"short")
    with pytest.raises(ValueError):
        cr.parse_subblocked_header(b"NOTMAGIC" + b"\x00" * 8)

    encrypted = cr.encrypt_subblocked(b"a" * 1024, key)
    tampered = bytearray(encrypted)
    tampered[-1] ^= 0x01
    with pytest.raises(ValueError):
        cr.decrypt_subblocked(bytes(tampered), key)
    with pytest.raises(ValueError):
        cr.decrypt(bytes(tampered), key)

    with pytest.raises(ValueError):
        cr.decrypt_subblock_at(encrypted[:-1], key, 0)
    with pytest.raises(ValueError):
        cr.decrypt_subblocked(encrypted[:-1], key)


def test_subblock_frame_order_is_authenticated(key: bytes):
    block_size = cr.SUBBLOCK_PLAINTEXT_SIZE
    plaintext = b"A" * block_size + b"B" * block_size
    encrypted = cr.encrypt_subblocked(plaintext, key)
    frame_len = block_size + cr.SUBBLOCK_OVERHEAD
    first_start = cr.SUBBLOCK_HEADER_SIZE
    second_start = first_start + frame_len
    swapped = bytearray(encrypted)
    swapped[first_start:second_start], swapped[second_start : second_start + frame_len] = (
        encrypted[second_start : second_start + frame_len],
        encrypted[first_start:second_start],
    )

    with pytest.raises(ValueError):
        cr.decrypt_subblock_at(bytes(swapped), key, 0)
    with pytest.raises(ValueError):
        cr.decrypt(bytes(swapped), key)


def test_empty_subblock_payload_has_valid_header_only(key: bytes):
    encrypted = cr.encrypt_subblocked(b"", key)
    assert len(encrypted) == cr.SUBBLOCK_HEADER_SIZE
    assert cr.parse_subblocked_header(encrypted) == (1, cr.SUBBLOCK_PLAINTEXT_SIZE, 0)
    assert cr.decrypt(encrypted, key) == b""
    with pytest.raises(ValueError):
        cr.decrypt_subblock_at(encrypted, key, 0)


def test_legacy_single_blob_and_migration_decrypt_still_work(key: bytes):
    legacy_plain = b"legacy single-blob payload"
    legacy_encrypted = cr.encrypt(legacy_plain, key)
    assert cr.is_subblocked_payload(legacy_encrypted) is False
    assert cr.decrypt(legacy_encrypted, key) == legacy_plain
    assert decrypt_with_migrations(legacy_encrypted, key, "file_chunk") == legacy_plain

    framed_encrypted = cr.encrypt_subblocked(b"framed payload", key)
    assert decrypt_with_migrations(framed_encrypted, key, "file_chunk") == b"framed payload"
