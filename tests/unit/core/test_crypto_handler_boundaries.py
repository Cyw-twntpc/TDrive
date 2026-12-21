"""High-precision boundary tests for crypto_handler to catch key/tag/length mutations."""

from __future__ import annotations

import base64
import hashlib
import hmac
from pathlib import Path

import pytest

from core_app.core import crypto_handler as ch


class TestCryptoHandlerKeyDerivationBoundaries:
    """Verify domain separation, deterministic derivation, caching, and fallback HWID."""

    def test_generate_key_matches_domain_separated_hmac_sha256(self):
        key = ch.generate_key("pw1", "salt1")
        expected = hmac.new(b"salt1", b"tdrive-file-key-v2:pw1", hashlib.sha256).digest()
        assert len(key) == 32
        assert key == expected
        # Avoid concatenation ambiguity ("ab" + "c" != "a" + "bc")
        assert ch.generate_key("bc", "a") != ch.generate_key("c", "ab")

    def test_generate_key_from_api_id_is_32_bytes_and_account_isolated(self):
        k1 = ch.generate_key_from_api_id("10001")
        k2 = ch.generate_key_from_api_id("10002")
        assert len(k1) == 32
        assert k1 == ch.generate_key_from_api_id("10001")
        assert k1 != k2

    def test_fallback_hwid_used_when_machineid_fails(self, monkeypatch):
        store: dict[tuple[str, str], str] = {}
        monkeypatch.setattr(ch.keyring, "get_password", lambda s, k: store.get((s, k)))
        monkeypatch.setattr(ch.keyring, "set_password", lambda s, k, v: store.__setitem__((s, k), v))
        monkeypatch.setattr(ch.machineid, "id", lambda: (_ for _ in ()).throw(RuntimeError("no hwid")))
        ch.clear_key_caches()

        salt1, combined1 = ch.get_local_kdf_inputs("42")
        salt2, combined2 = ch.get_local_kdf_inputs("42")
        assert len(salt1) == 32
        assert salt1 == salt2
        assert combined1 == combined2
        assert (ch._KEYRING_SERVICE, ch._KEYRING_FALLBACK_HWID_KEY) in store
        assert (ch._KEYRING_SERVICE, ch._KEYRING_KEY) in store


class TestCryptoHandlerAesGcmBoundaries:
    """Verify AES-GCM overhead checks, tamper detection, and type boundaries."""

    @pytest.mark.parametrize("bad_len", [0, 1, 12, 27])
    def test_decrypt_rejects_payload_shorter_than_28_bytes(self, bad_len: int):
        key = ch.generate_key("pw", "salt")
        with pytest.raises(ValueError, match="28 bytes"):
            ch.decrypt(b"\x00" * bad_len, key)

    def test_decrypt_rejects_non_bytes_input(self):
        key = ch.generate_key("pw", "salt")
        with pytest.raises(ValueError):
            ch.decrypt("not-bytes", key)  # type: ignore[arg-type]

    def test_encrypt_decrypt_roundtrip_empty_and_memoryview(self):
        key = ch.generate_key("pw", "salt")
        ct_empty = ch.encrypt(b"", key)
        assert len(ct_empty) == 28
        assert ch.decrypt(ct_empty, key) == b""

        payload = b"hello-tdrive-crypto"
        ct = ch.encrypt(payload, key)
        assert len(ct) == 12 + len(payload) + 16
        assert ch.decrypt(memoryview(ct), key) == payload
        assert ch.decrypt(bytearray(ct), key) == payload

    @pytest.mark.parametrize("flip_index", [0, 12, -1])
    def test_decrypt_detects_tampering_in_iv_ciphertext_and_tag(self, flip_index: int):
        key = ch.generate_key("pw", "salt")
        tampered = bytearray(ch.encrypt(b"integrity-check", key))
        tampered[flip_index] ^= 0xFF
        with pytest.raises(ValueError, match="invalid or the key is incorrect"):
            ch.decrypt(bytes(tampered), key)

    def test_decrypt_secure_data_boundaries(self, monkeypatch):
        store: dict[tuple[str, str], str] = {}
        monkeypatch.setattr(ch.keyring, "get_password", lambda s, k: store.get((s, k)))
        monkeypatch.setattr(ch.keyring, "set_password", lambda s, k, v: store.__setitem__((s, k), v))
        monkeypatch.setattr(ch.machineid, "id", lambda: "synthetic-hwid-001")
        ch.clear_key_caches()

        data = {"session": "abc", "group_id": -1001}
        enc = ch.encrypt_secure_data(data, "777")
        assert ch.decrypt_secure_data(enc, "777") == data
        assert ch.decrypt_secure_data(enc, "888") is None

        # Short payload (< 28 bytes after base64 decode) returns None
        too_short = base64.b64encode(b"\x01" * 27).decode("utf-8")
        assert ch.decrypt_secure_data(too_short, "777") is None

        # Invalid base64 returns None
        assert ch.decrypt_secure_data("!!!not-b64!!!", "777") is None

        # Tampered tag returns None
        raw = bytearray(base64.b64decode(enc.encode("utf-8")))
        raw[-1] ^= 0x01
        assert ch.decrypt_secure_data(base64.b64encode(raw).decode("utf-8"), "777") is None


class TestCryptoHandlerHashingBoundaries:
    """Verify hash_bytes and multi-buffer streaming hash_data."""

    def test_hash_bytes_and_hash_data_match_stdlib(self, tmp_path: Path):
        data = b"T" * (ch._HASH_BUFFER_SIZE + 517)
        target = tmp_path / "big.bin"
        target.write_bytes(data)
        expected = hashlib.sha256(data).hexdigest()
        assert ch.hash_bytes(data) == expected
        assert ch.hash_data(str(target)) == expected
