"""Pure in-memory unit tests for text encoding detection and pagination."""

import pytest

from core_app.application.preview.text.paginator import (
    compute_page_offsets,
    decode_window,
    detect_text_encoding,
    trim_utf8_boundary,
)


pytestmark = pytest.mark.unit


def test_detect_text_encoding_variants():
    assert detect_text_encoding(b"") == "utf-8"
    assert detect_text_encoding(b"hello ascii\n") == "utf-8"
    assert detect_text_encoding("你好世界\n".encode("utf-8")) == "utf-8"
    assert detect_text_encoding(b"\xff\xfe" + "hi\n".encode("utf-16le")) == "utf-16le"
    assert detect_text_encoding(b"\xfe\xff" + "hi\n".encode("utf-16be")) == "utf-16be"
    assert detect_text_encoding(b"\xff\xfe\x00\x00" + "hi\n".encode("utf-32le")) == "utf-32le"
    assert detect_text_encoding(b"\x00\x00\xfe\xff" + "hi\n".encode("utf-32be")) == "utf-32be"
    big5_sample = ("中文測試編碼資料" * 20).encode("big5")
    detected = detect_text_encoding(big5_sample)
    assert detected and detected.lower() != "utf-8"


def test_compute_page_offsets_lines_and_eof():
    assert compute_page_offsets(b"", "utf-8") == [0]

    short = b"\n".join(f"line {i}".encode("ascii") for i in range(10)) + b"\n"
    assert compute_page_offsets(short, "utf-8") == [0, len(short)]

    exact_100 = b"".join(f"line {i}\n".encode("ascii") for i in range(100))
    offsets_100 = compute_page_offsets(exact_100, "utf-8")
    assert offsets_100[0] == 0 and offsets_100[-1] == len(exact_100)

    exact_205 = b"".join(f"line {i}\n".encode("ascii") for i in range(205))
    offsets_205 = compute_page_offsets(exact_205, "utf-8")
    assert len(offsets_205) == 4  # [0, line 100, line 200, EOF]
    assert offsets_205[-1] == len(exact_205)


def test_compute_page_offsets_utf8_and_utf16_utf32_alignment():
    # Single line larger than max_page_bytes containing 3-byte CJK and 4-byte emoji chars
    payload = ("中😀" * 100).encode("utf-8")
    offsets = compute_page_offsets(payload, "utf-8", max_page_bytes=50)
    assert offsets[0] == 0 and offsets[-1] == len(payload)
    for start, end in zip(offsets, offsets[1:]):
        chunk = payload[start:end]
        # Every slice must decode cleanly as strict UTF-8
        chunk.decode("utf-8")

    # UTF-16LE and UTF-32LE alignments
    u16 = ("ab\ncd\nef\n").encode("utf-16le")
    u16_offsets = compute_page_offsets(u16, "utf-16le", lines_per_page=1, max_page_bytes=64)
    assert u16_offsets[-1] == len(u16)
    assert all(o % 2 == 0 for o in u16_offsets)

    u32 = ("ab\ncd\nef\n").encode("utf-32le")
    u32_offsets = compute_page_offsets(u32, "utf-32le", lines_per_page=1, max_page_bytes=64)
    assert u32_offsets[-1] == len(u32)
    assert all(o % 4 == 0 for o in u32_offsets)


def test_trim_utf8_boundary_and_decode_window():
    raw_2 = "é".encode("utf-8")
    raw_3 = "中".encode("utf-8")
    raw_4 = "😀".encode("utf-8")

    assert trim_utf8_boundary(b"a" + raw_2[:1]) == b"a"
    assert trim_utf8_boundary(b"a" + raw_3[:2]) == b"a"
    assert trim_utf8_boundary(b"a" + raw_4[:3]) == b"a"
    assert trim_utf8_boundary(b"a" + raw_4) == b"a" + raw_4

    utf16_bytes = b"\xff\xfe" + "hello".encode("utf-16le")
    assert decode_window(utf16_bytes).lstrip("\ufeff") == "hello"
    assert decode_window(b"\xef\xbb\xbfhello") == "hello"
