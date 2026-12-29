"""Unit tests for the immutable binary TDTP thumbnail pack codec and validation helpers."""

import io
import struct

from PIL import Image
import pytest

from core_app.application.file_system.thumbnail import pack_codec


def _make_webp_bytes(size=(32, 24), color=(10, 120, 220)) -> bytes:
    """Create valid small WebP thumbnail bytes."""
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="WEBP", quality=75, method=4)
    return buf.getvalue()


def _make_jpeg_bytes(size=(32, 24), color=(220, 60, 10)) -> bytes:
    """Create valid legacy JPEG thumbnail bytes."""
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def test_encode_decode_roundtrip_sorted_deterministic():
    blob_a = _make_webp_bytes(color=(1, 2, 3))
    blob_b = _make_webp_bytes(color=(4, 5, 6))
    built_1 = pack_codec.encode_pack({20: blob_b, 5: blob_a})
    built_2 = pack_codec.encode_pack({5: blob_a, 20: blob_b})

    assert built_1.payload == built_2.payload
    assert built_1.pack_hash == built_2.pack_hash
    assert built_1.total_entries == 2
    assert built_1.total_bytes == len(built_1.payload)

    spans = pack_codec.decode_pack_directory(built_1.payload)
    assert list(spans.keys()) == [5, 20]
    assert pack_codec.extract_pack_slice(built_1.payload, spans[5].offset, spans[5].length) == blob_a
    assert pack_codec.decode_pack_all(built_1.payload) == {5: blob_a, 20: blob_b}


def test_slice_packs_respects_limit_and_allows_single_oversized_entry():
    assert pack_codec.slice_packs({}) == []

    small_a = b"a" * 60
    small_b = b"b" * 60
    small_c = b"c" * 60
    # Header (12) + 2 entries (2 * (16 + 60) = 152) = 164 > 120, so split into separate packs.
    packs = pack_codec.slice_packs({1: small_a, 2: small_b, 3: small_c}, max_pack_bytes=120)
    assert len(packs) == 3
    assert all(p.total_bytes <= 120 for p in packs)

    # A single oversized entry still produces its own pack rather than being dropped.
    huge = b"x" * 500
    mixed = pack_codec.slice_packs({1: small_a, 2: huge, 3: small_b}, max_pack_bytes=150)
    assert len(mixed) == 3
    assert pack_codec.decode_pack_all(mixed[1].payload) == {2: huge}


def test_encode_and_decode_reject_invalid_inputs():
    with pytest.raises(ValueError):
        pack_codec.encode_pack({})
    with pytest.raises(ValueError):
        pack_codec.encode_pack({0: b"abc"})
    with pytest.raises(ValueError):
        pack_codec.encode_pack({1: b""})

    with pytest.raises(ValueError):
        pack_codec.decode_pack_directory(b"short")
    with pytest.raises(ValueError):
        pack_codec.decode_pack_directory(struct.pack("<4sHHI", b"BAD!", 1, 0, 0))
    with pytest.raises(ValueError):
        pack_codec.decode_pack_directory(struct.pack("<4sHHI", b"TDTP", 99, 0, 0))
    # Truncated directory (claims 1 entry but payload ends at header)
    with pytest.raises(ValueError):
        pack_codec.decode_pack_directory(struct.pack("<4sHHI", b"TDTP", 1, 0, 1))
    # Out-of-bounds offset/length
    bad_dir = struct.pack("<4sHHI", b"TDTP", 1, 0, 1) + struct.pack("<QII", 1, 28, 99)
    with pytest.raises(ValueError):
        pack_codec.decode_pack_directory(bad_dir)


def test_validate_thumbnail_bytes_webp_and_jpeg():
    assert pack_codec.validate_thumbnail_bytes(_make_webp_bytes()) is True
    assert pack_codec.validate_thumbnail_bytes(_make_jpeg_bytes()) is True
    assert pack_codec.validate_thumbnail_bytes(b"") is False
    assert pack_codec.validate_thumbnail_bytes(b"not an image") is False
    assert pack_codec.validate_thumbnail_bytes(b"RIFF\x10\x00\x00\x00WEBPcorrupt") is False


def test_classify_media_decode_failure_disguised_vs_transient():
    from PIL import UnidentifiedImageError

    assert pack_codec.classify_media_decode_failure(b"just plain notes\nline 2", ".jpg") is True
    assert pack_codec.classify_media_decode_failure(b"PK\x03\x04\x14\x00\x00\x00", ".jpg") is True
    assert pack_codec.classify_media_decode_failure(b"%PDF-1.7\n", ".png") is True
    assert pack_codec.classify_media_decode_failure(b"\x7fELF\x02\x01", ".mp4") is True
    assert pack_codec.classify_media_decode_failure(b"MZ\x90\x00", ".jpg") is True
    assert pack_codec.classify_media_decode_failure(b"\xff\xd8\xff\x00", ".jpg", UnidentifiedImageError("bad")) is True

    # Empty data and network/IO exceptions remain transient (never non_media).
    assert pack_codec.classify_media_decode_failure(b"", ".jpg") is False
    assert (
        pack_codec.classify_media_decode_failure(b"\xff\xd8\xff\xe0\x00\x10JFIF", ".jpg", TimeoutError("net")) is False
    )
    assert pack_codec.classify_media_decode_failure(b"\x00\x01\x02\x03", ".mp4", ConnectionError("drop")) is False


@pytest.mark.asyncio
async def test_pack_publisher_uses_client_hub_slot_and_records_sender(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from core_app.application.file_system.thumbnail.pack_publisher import ThumbnailPackPublisher
    from core_app.infrastructure.database.main_db.database import DatabaseConnection
    from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
    from core_app.infrastructure.telegram.client_hub import TelegramClientHub

    DatabaseConnection._instance = None
    db = DatabaseConnection(":memory:")
    try:
        repo = FileRepository(db)
        with db.locked_connection() as conn:
            root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()[0]
        fid, _ = repo.add_file(root_id, "img.webp", file_hash="h_img", size=128, modif_date_ts=1.0)

        main = SimpleNamespace(_self_id=9001, is_connected=lambda: True)
        hub = TelegramClientHub()
        hub.attach_main_client(main, user_id=9001)
        shared_state = SimpleNamespace(
            client=main,
            client_hub=hub,
            group_id=-100777,
            active_group_index=1,
            active_telegram_group_id=-100777,
            current_group_msg_count=0,
        )
        upload_mock = AsyncMock(return_value=[[1, 612, "hash_val"]])
        monkeypatch.setattr(
            "core_app.application.file_system.thumbnail.pack_publisher.telegram_comms.upload_data_as_file",
            upload_mock,
        )
        monkeypatch.setattr(
            "core_app.application.file_system.thumbnail.pack_publisher.telegram_comms.check_and_rotate_group_if_needed",
            AsyncMock(),
        )
        publisher = ThumbnailPackPublisher(db, MagicMock(), shared_state)
        published = await publisher.publish_thumbnails(main, {fid: _make_webp_bytes()})

        assert fid in published
        assert hub.sender_cache.get(-100777, 612) == (9001, False)
        assert hub.slot_pool.snapshot() == {}
    finally:
        DatabaseConnection._instance = None
