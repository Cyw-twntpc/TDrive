"""Pure, I/O-free text encoding detection, UTF-8 boundary trimming, and pagination helpers."""

import logging

logger = logging.getLogger(__name__)

DEFAULT_LINES_PER_PAGE = 100
DEFAULT_MAX_PAGE_BYTES = 512 * 1024
ENCODING_SAMPLE_BYTES = 65536

_NON_UTF8_BOMS = (b"\xff\xfe", b"\xfe\xff", b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")


def trim_utf8_boundary(sample: bytes) -> bytes:
    """Trim trailing incomplete UTF-8 multi-byte sequence if sliced mid-character."""
    cut = len(sample)
    for back in range(1, min(4, cut) + 1):
        b = sample[cut - back]
        if (b & 0xC0) == 0xC0:
            expected_len = 2 if (b & 0xE0) == 0xC0 else (3 if (b & 0xF0) == 0xE0 else 4)
            if back < expected_len:
                return sample[: cut - back]
            break
        if (b & 0x80) == 0:
            break
    return sample


def detect_text_encoding(data: bytes) -> str:
    """Detect the byte encoding of text data with BOM and UTF-8 fast paths before chardet."""
    if not data:
        return "utf-8"

    # Explicit BOM checks for UTF-32/UTF-16 (UTF-32 LE starts with UTF-16 LE prefix, check 4-byte first).
    if data.startswith(b"\xff\xfe\x00\x00"):
        return "utf-32le"
    if data.startswith(b"\x00\x00\xfe\xff"):
        return "utf-32be"
    if data.startswith(b"\xff\xfe"):
        return "utf-16le"
    if data.startswith(b"\xfe\xff"):
        return "utf-16be"

    sample = trim_utf8_boundary(data[:ENCODING_SAMPLE_BYTES]) if len(data) > ENCODING_SAMPLE_BYTES else data
    try:
        sample.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        pass

    enc = "utf-8"
    try:
        import chardet

        res = chardet.detect(sample)
        if res and res["encoding"]:
            enc = res["encoding"]

        # Normalize encoding names for pagination where BOM is absent in subsequent pages.
        enc_lower = enc.lower()
        if enc_lower == "ascii":
            enc = "utf-8"
        elif enc_lower == "utf-16":
            if data.startswith(b"\xfe\xff"):
                enc = "utf-16be"
            else:
                enc = "utf-16le"
        elif enc_lower == "utf-32":
            if data.startswith(b"\x00\x00\xfe\xff"):
                enc = "utf-32be"
            else:
                enc = "utf-32le"
    except Exception as e:
        logger.debug("Page index encoding detection failed, using utf-8: %s", e)
        return "utf-8"
    return enc


def _newline_spec(encoding: str) -> tuple[bytes, int, bool]:
    """Return (newline_bytes, code_unit_size, is_utf8_like) for the given encoding."""
    enc_lower = (encoding or "utf-8").lower()
    if "utf-16le" in enc_lower:
        return b"\x0a\x00", 2, False
    if "utf-16be" in enc_lower:
        return b"\x00\x0a", 2, False
    if "utf-32le" in enc_lower:
        return b"\x0a\x00\x00\x00", 4, False
    if "utf-32be" in enc_lower:
        return b"\x00\x00\x00\x0a", 4, False
    is_utf8_like = "utf-8" in enc_lower or "utf8" in enc_lower
    return b"\n", 1, is_utf8_like


def compute_page_offsets(
    data: bytes,
    encoding: str,
    *,
    lines_per_page: int = DEFAULT_LINES_PER_PAGE,
    max_page_bytes: int = DEFAULT_MAX_PAGE_BYTES,
) -> list[int]:
    """Compute byte offsets partitioning text data by line count and max page byte size."""
    if not data:
        return [0]

    nl_bytes, unit_size, is_utf8_like = _newline_spec(encoding)
    offsets = [0]
    pos = 0
    lines = 0

    def _find_aligned_newline(start: int) -> int:
        search_pos = start
        while True:
            found = data.find(nl_bytes, search_pos)
            if found == -1:
                return -1
            if unit_size == 1 or (found % unit_size) == 0:
                return found
            search_pos = found + 1

    def _aligned_split_pos(start: int, raw_end: int) -> int:
        split_pos = raw_end
        if unit_size > 1:
            split_pos -= split_pos % unit_size
        elif is_utf8_like and split_pos < len(data):
            # Back off UTF-8 continuation bytes (10xxxxxx) so multibyte sequences stay intact.
            for _ in range(3):
                if split_pos <= start or (data[split_pos] & 0xC0) != 0x80:
                    break
                split_pos -= 1
        if split_pos <= start:
            return raw_end
        return split_pos

    while True:
        found = _find_aligned_newline(pos)
        next_pos = len(data) if found == -1 else found + len(nl_bytes)

        while next_pos - offsets[-1] > max_page_bytes:
            split_pos = _aligned_split_pos(offsets[-1], offsets[-1] + max_page_bytes)
            offsets.append(split_pos)

        if next_pos == len(data):
            break

        lines += 1
        if lines % lines_per_page == 0 and offsets[-1] != next_pos:
            offsets.append(next_pos)

        pos = next_pos

    # Ensure final offset reaches EOF so the trailing page is never truncated.
    if len(data) > 0 and offsets[-1] != len(data):
        offsets.append(len(data))

    return offsets


def decode_window(data: bytes) -> str:
    """Fast-path UTF-8 decoding before falling back to bounded chardet detection."""
    if not data.startswith(_NON_UTF8_BOMS):
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            pass
    try:
        import chardet

        sample = trim_utf8_boundary(data[:ENCODING_SAMPLE_BYTES]) if len(data) > ENCODING_SAMPLE_BYTES else data
        enc = chardet.detect(sample)["encoding"]
        if enc:
            return data.decode(enc, errors="replace")
    except Exception as e:
        logger.debug("Window encoding detection failed, falling back to utf-8: %s", e)
    return data.decode("utf-8", errors="replace")
