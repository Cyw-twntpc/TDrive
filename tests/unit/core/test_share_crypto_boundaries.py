"""Boundary and mutation-hardening unit tests for core_app.core.share_crypto."""

from __future__ import annotations

import hashlib
import hmac

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from core_app.core import share_crypto as sc


def _seal_raw_envelope(plaintext: bytes, nonce4: bytes = b"\x01\x02\x03\x04") -> str:
    """Encrypt and authenticate an arbitrary envelope payload to test decoder boundaries."""
    enc = Cipher(algorithms.AES(sc._LINK_ENC_KEY), modes.CTR(sc._derive_ctr_iv(nonce4))).encryptor()
    ct = enc.update(plaintext) + enc.finalize()
    tag4 = hmac.new(sc._LINK_MAC_KEY, nonce4 + ct, hashlib.sha256).digest()[: sc._LINK_TAG_LENGTH]
    return f"{sc.SHARE_LINK_PREFIX}{sc._urlsafe_b64encode(nonce4 + ct + tag4)}"


class TestBase64AndVarintBoundaries:
    """Kill mutants in _urlsafe_b64decode and varint encoding/decoding."""

    @pytest.mark.parametrize("raw", [b"", b"a", b"ab", b"abc", b"abcd", b"abcde"])
    def test_urlsafe_b64_roundtrip_all_mod4_lengths(self, raw: bytes):
        # Covers len(encoded) % 4 in {0, 2, 3} so `% 4` vs `^ 4` is killed deterministically.
        encoded = sc._urlsafe_b64encode(raw)
        if not raw:
            with pytest.raises(ValueError):
                sc._urlsafe_b64decode(encoded)
            return
        assert sc._urlsafe_b64decode(encoded) == raw
        assert "=" not in encoded

    @pytest.mark.parametrize("value", [1, 127, 128, 129, 16383, 16384, (1 << 32) | 42, (1 << 40) | 777])
    def test_varint_roundtrip_single_and_multibyte(self, value: int):
        # Exercises multi-byte continuation bit `(n & 0x7F) | 0x80` and shift boundaries.
        encoded = sc._encode_varint(value)
        decoded, offset = sc._decode_varint(encoded, 0)
        assert decoded == value
        assert offset == len(encoded)
        if value >= 0x80:
            assert len(encoded) >= 2
            assert (encoded[0] & 0x80) == 0x80
        else:
            assert len(encoded) == 1

    def test_pack_invite_hash_distinguishes_canonical_b64_and_ascii(self):
        # Canonical base64url invite hash packs compactly with _FLAG_INVITE_B64 set
        flags_b64, raw_b64 = sc._pack_invite_hash("AbCdEfGhIjKlMnOp")
        assert flags_b64 == sc._FLAG_INVITE_B64
        assert sc._unpack_invite_hash(flags_b64, raw_b64) == "AbCdEfGhIjKlMnOp"

        # Non-canonical ASCII (length 5 is invalid unpadded base64url) falls back to raw ASCII
        flags_ascii, raw_ascii = sc._pack_invite_hash("abcde")
        assert flags_ascii == 0
        assert raw_ascii == b"abcde"
        assert sc._unpack_invite_hash(flags_ascii, raw_ascii) == "abcde"


class TestShareLinkEnvelopeBoundaries:
    """Kill mutants in envelope length, version flag, invite length, and trailing bytes validation."""

    @pytest.mark.parametrize(
        ("invite", "msg_id"),
        [
            ("AbCdEfGhIjKlMnOp", 1),
            ("AbCdEfGhIjKlMnOp", 128),
            ("AbCdEfGhIjKlMnOp", (1 << 32) | 999),
            ("abcde", 50000),
        ],
    )
    def test_share_link_roundtrip_multibyte_and_ascii(self, invite: str, msg_id: int):
        key_bytes, key_b64 = sc.generate_package_key()
        link = sc.encode_share_link(invite, msg_id, key_b64)
        parsed = sc.decode_share_link(link)

        assert parsed["version"] == 1
        assert parsed["invite_hash"] == invite
        assert parsed["pkg_msg_id"] == msg_id
        assert parsed["pkg_key"] == key_bytes
        assert parsed["pkg_key_b64"] == key_b64

    def test_decode_rejects_exact_truncated_envelope(self):
        # min_envelope_len = 4 (nonce) + 1 (hdr) + 1 (invite) + 1 (varint) + 16 (key) + 4 (tag) = 27 bytes
        too_short = f"{sc.SHARE_LINK_PREFIX}{sc._urlsafe_b64encode(b'x' * 26)}"
        with pytest.raises(ValueError, match="truncated"):
            sc.decode_share_link(too_short)

    def test_decode_rejects_version_bit_zero_invite_and_overflow_invite_len(self):
        key_bytes, _ = sc.generate_package_key()
        # Unsupported version flag
        with pytest.raises(ValueError, match="version"):
            sc.decode_share_link(_seal_raw_envelope(bytes([sc._FLAG_VERSION_BIT | 1]) + b"a" + b"\x01" + key_bytes))
        # Zero invite length (pad to >= min_envelope_len so inner check runs)
        with pytest.raises(ValueError, match="Malformed invite hash length"):
            sc.decode_share_link(_seal_raw_envelope(bytes([0]) + b"\x01\x01" + key_bytes))
        # invite_len claims 1 byte more than available plaintext
        with pytest.raises(ValueError, match="Malformed invite hash length"):
            sc.decode_share_link(_seal_raw_envelope(bytes([2]) + b"a" + b"\x01" + key_bytes))
        # Trailing garbage byte after package key
        with pytest.raises(ValueError, match="trailing"):
            sc.decode_share_link(_seal_raw_envelope(bytes([1]) + b"a" + b"\x01" + key_bytes + b"\x00"))

    @pytest.mark.parametrize(
        "bad_input",
        [
            "",
            "   ",
            123,
            "https://example.com/nope",
            "tdrive://s/",
        ],
    )
    def test_invalid_inputs_raise_value_error(self, bad_input):
        with pytest.raises(ValueError):
            if isinstance(bad_input, str) and bad_input.startswith("tdrive://"):
                sc.decode_share_link(bad_input)
            else:
                sc.extract_invite_hash(bad_input)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_msg_id", [0, -1, True, False, "10"])
    def test_encode_rejects_invalid_msg_id(self, bad_msg_id):
        _, key_b64 = sc.generate_package_key()
        with pytest.raises(ValueError, match="positive integer"):
            sc.encode_share_link("AbCdEfGhIjKlMnOp", bad_msg_id, key_b64)  # type: ignore[arg-type]

    def test_package_encrypt_decrypt_and_error_guards(self):
        key_bytes, _ = sc.generate_package_key()
        payload = {"v": 2, "name": "report.pdf", "items": list(range(20))}
        blob = sc.encrypt_share_package(payload, key_bytes)

        assert sc.decrypt_share_package(blob, key_bytes) == payload
        with pytest.raises(ValueError):
            sc.encrypt_share_package("not-a-dict", key_bytes)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            sc.encrypt_share_package(payload, b"short")
        with pytest.raises(ValueError):
            sc.decrypt_share_package(blob[:-1] + bytes([blob[-1] ^ 0xFF]), key_bytes)
        with pytest.raises(ValueError):
            sc.decrypt_share_package(b"short", key_bytes)
