"""Cryptography and compact binary link encoding helpers for TDrive-to-TDrive sharing."""

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import zlib
from typing import Any, Dict, Tuple

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from core_app.core import crypto_handler

logger = logging.getLogger(__name__)

SHARE_LINK_PREFIX = "tdrive://s/"
_SHARE_LINK_FIXED_KEY_STRING = "TDrive-Share-Link-Fixed-Secret-Key-v1-2026"
_LINK_ENC_KEY = hashlib.sha256((_SHARE_LINK_FIXED_KEY_STRING + ":enc").encode("utf-8")).digest()
_LINK_MAC_KEY = hashlib.sha256((_SHARE_LINK_FIXED_KEY_STRING + ":mac").encode("utf-8")).digest()
_PACKAGE_KEY_LENGTH = 16
MAX_SHARE_PACKAGE_BYTES = 32 * 1024 * 1024
_LINK_NONCE_LENGTH = 4
_LINK_TAG_LENGTH = 4
_FLAG_INVITE_B64 = 0x80
_FLAG_VERSION_BIT = 0x40
_INVITE_LEN_MASK = 0x3F
_INVITE_URL_PATTERNS = (
    re.compile(r"(?:https?://)?t\.me/\+([A-Za-z0-9_-]+)$"),
    re.compile(r"(?:https?://)?t\.me/joinchat/([A-Za-z0-9_-]+)$"),
)


def _urlsafe_b64encode(data: bytes) -> str:
    """Encode raw bytes to unpadded URL-safe base64 ASCII string."""
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _urlsafe_b64decode(encoded: str) -> bytes:
    """Decode padded or unpadded URL-safe base64 string into bytes."""
    if not isinstance(encoded, str) or not encoded:
        raise ValueError("Encoded base64 value must be a non-empty string.")
    padded = encoded + ("=" * ((4 - len(encoded) % 4) % 4))
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def _derive_package_aes_key(pkg_key: bytes) -> bytes:
    """Expand the 128-bit package seed into a 256-bit key for inner AES-256-GCM encryption."""
    return hashlib.sha256(b"TDrive-Share-PkgKey-v1:" + bytes(pkg_key)).digest()


def _derive_ctr_iv(nonce4: bytes) -> bytes:
    """Expand the 4-byte link nonce into a 16-byte AES-CTR IV."""
    return hashlib.sha256(b"TDrive-Link-CTR:" + nonce4).digest()[:16]


def _encode_varint(value: int) -> bytes:
    """Encode a positive integer into unsigned LEB128 varint bytes."""
    if value <= 0:
        raise ValueError("Varint value must be a positive integer.")
    out = bytearray()
    n = value
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _decode_varint(data: bytes, offset: int) -> Tuple[int, int]:
    """Decode an unsigned LEB128 varint starting at offset, returning (value, next_offset)."""
    value = 0
    shift = 0
    pos = offset
    while pos < len(data):
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            if value <= 0:
                raise ValueError("Share link payload has invalid package message ID.")
            return value, pos
        shift += 7
        if shift > 63:
            raise ValueError("Share link varint overflow.")
    raise ValueError("Truncated varint in share link payload.")


def _pack_invite_hash(clean_hash: str) -> Tuple[int, bytes]:
    """Pack invite hash into raw binary if losslessly URL-safe base64 decodable, else ASCII."""
    try:
        raw = _urlsafe_b64decode(clean_hash)
        if raw and _urlsafe_b64encode(raw) == clean_hash and len(raw) <= _INVITE_LEN_MASK:
            return _FLAG_INVITE_B64, raw
    except Exception as exc:
        logger.debug("Invite hash is not canonical base64url; falling back to ASCII: %s", exc)
    ascii_bytes = clean_hash.encode("ascii")
    if not (1 <= len(ascii_bytes) <= _INVITE_LEN_MASK):
        raise ValueError("Telegram invite hash length is out of supported compact range (1-63 bytes).")
    return 0, ascii_bytes


def _unpack_invite_hash(flags: int, raw_invite: bytes) -> str:
    """Reconstruct and validate invite hash string from packed header flags and bytes."""
    if flags & _FLAG_INVITE_B64:
        invite_hash = _urlsafe_b64encode(raw_invite)
    else:
        invite_hash = raw_invite.decode("ascii")
    if not invite_hash or not re.fullmatch(r"[A-Za-z0-9_-]+", invite_hash):
        raise ValueError("Share link payload contains invalid invite hash.")
    return invite_hash


def generate_package_key() -> Tuple[bytes, str]:
    """Generate a random 16-byte (128-bit) package seed and its unpadded URL-safe base64 string."""
    raw_key = secrets.token_bytes(_PACKAGE_KEY_LENGTH)
    return raw_key, _urlsafe_b64encode(raw_key)


def decode_package_key(key_str: str) -> bytes:
    """Decode and validate a 16-byte package seed from URL-safe base64."""
    raw_key = _urlsafe_b64decode(key_str)
    if len(raw_key) != _PACKAGE_KEY_LENGTH:
        raise ValueError(f"Invalid package key length: expected {_PACKAGE_KEY_LENGTH}, got {len(raw_key)}")
    return raw_key


def encrypt_share_package(package_dict: Dict[str, Any], pkg_key: bytes) -> bytes:
    """Serialize, zlib-compress, and AES-256-GCM encrypt a share metadata package."""
    if not isinstance(package_dict, dict):
        raise ValueError("Share package payload must be a dictionary.")
    if not isinstance(pkg_key, (bytes, bytearray)) or len(pkg_key) != _PACKAGE_KEY_LENGTH:
        raise ValueError("Invalid package encryption key.")
    raw_json = json.dumps(package_dict, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    compressed = zlib.compress(raw_json, level=6)
    return crypto_handler.encrypt(compressed, _derive_package_aes_key(bytes(pkg_key)))


def decrypt_share_package(encrypted_bytes: bytes, pkg_key: bytes) -> Dict[str, Any]:
    """Decrypt and decompress a share metadata package, validating its dictionary structure."""
    if not isinstance(encrypted_bytes, (bytes, bytearray)) or len(encrypted_bytes) < 29:
        raise ValueError("Encrypted share package payload is empty or malformed.")
    if not isinstance(pkg_key, (bytes, bytearray)) or len(pkg_key) != _PACKAGE_KEY_LENGTH:
        raise ValueError("Invalid package decryption key.")
    compressed = crypto_handler.decrypt(bytes(encrypted_bytes), _derive_package_aes_key(bytes(pkg_key)))
    decompressor = zlib.decompressobj()
    decompressed = decompressor.decompress(compressed, MAX_SHARE_PACKAGE_BYTES)
    if decompressor.unconsumed_tail or not decompressor.eof:
        raise ValueError("Share package exceeds maximum allowed decompressed size.")
    raw_json = decompressed.decode("utf-8")
    parsed = json.loads(raw_json)
    if not isinstance(parsed, dict):
        raise ValueError("Decrypted share package must be a JSON object.")
    return parsed


def extract_invite_hash(invite_link_or_hash: str) -> str:
    """Extract the bare Telegram invite hash from a full t.me invite link or raw hash."""
    if not isinstance(invite_link_or_hash, str):
        raise ValueError("Invite link must be a string.")
    candidate = invite_link_or_hash.strip()
    if not candidate:
        raise ValueError("Invite link cannot be empty.")
    for pattern in _INVITE_URL_PATTERNS:
        match = pattern.match(candidate)
        if match:
            return match.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]+", candidate):
        return candidate
    raise ValueError(f"Unsupported Telegram invite link format: {invite_link_or_hash}")


def encode_share_link(invite_hash: str, pkg_msg_id: int, pkg_key_b64: str) -> str:
    """Pack, AES-256-CTR encrypt, and 4B-HMAC authenticate share metadata into a compact tdrive://s/ link."""
    clean_hash = extract_invite_hash(invite_hash)
    if not isinstance(pkg_msg_id, int) or isinstance(pkg_msg_id, bool) or pkg_msg_id <= 0:
        raise ValueError("pkg_msg_id must be a positive integer.")
    raw_pkg_key = decode_package_key(pkg_key_b64)

    flags, invite_bytes = _pack_invite_hash(clean_hash)
    header = flags | len(invite_bytes)
    plaintext = bytes([header]) + invite_bytes + _encode_varint(int(pkg_msg_id)) + raw_pkg_key

    nonce4 = secrets.token_bytes(_LINK_NONCE_LENGTH)
    encryptor = Cipher(algorithms.AES(_LINK_ENC_KEY), modes.CTR(_derive_ctr_iv(nonce4))).encryptor()
    ciphertext = encryptor.update(plaintext) + encryptor.finalize()
    tag4 = hmac.new(_LINK_MAC_KEY, nonce4 + ciphertext, hashlib.sha256).digest()[:_LINK_TAG_LENGTH]
    return f"{SHARE_LINK_PREFIX}{_urlsafe_b64encode(nonce4 + ciphertext + tag4)}"


def decode_share_link(share_link: str) -> Dict[str, Any]:
    """Verify, decrypt, and unpack a compact tdrive://s/ link into invite_hash, pkg_msg_id, and pkg_key."""
    if not isinstance(share_link, str):
        raise ValueError("Share link must be a string.")
    stripped = share_link.strip()
    if not stripped.startswith(SHARE_LINK_PREFIX):
        raise ValueError("Share link must start with 'tdrive://s/'.")

    token = stripped[len(SHARE_LINK_PREFIX):].strip()
    if not token:
        raise ValueError("Share link token is empty.")

    try:
        envelope = _urlsafe_b64decode(token)
    except Exception as exc:
        raise ValueError(f"Failed to decode share link: {exc}") from exc

    min_envelope_len = _LINK_NONCE_LENGTH + 1 + 1 + 1 + _PACKAGE_KEY_LENGTH + _LINK_TAG_LENGTH
    if len(envelope) < min_envelope_len:
        raise ValueError("Share link payload is truncated.")

    nonce4 = envelope[:_LINK_NONCE_LENGTH]
    ciphertext = envelope[_LINK_NONCE_LENGTH:-_LINK_TAG_LENGTH]
    tag4 = envelope[-_LINK_TAG_LENGTH:]
    expected_tag4 = hmac.new(_LINK_MAC_KEY, nonce4 + ciphertext, hashlib.sha256).digest()[:_LINK_TAG_LENGTH]
    if not hmac.compare_digest(expected_tag4, tag4):
        raise ValueError("Failed to decode share link: authentication tag mismatch.")

    decryptor = Cipher(algorithms.AES(_LINK_ENC_KEY), modes.CTR(_derive_ctr_iv(nonce4))).decryptor()
    plaintext = decryptor.update(ciphertext) + decryptor.finalize()

    header = plaintext[0]
    if header & _FLAG_VERSION_BIT:
        raise ValueError("Unsupported share link payload version.")
    invite_len = header & _INVITE_LEN_MASK
    if invite_len == 0 or 1 + invite_len + 1 + _PACKAGE_KEY_LENGTH > len(plaintext):
        raise ValueError("Malformed invite hash length in share link.")

    raw_invite = plaintext[1:1 + invite_len]
    pkg_msg_id, key_offset = _decode_varint(plaintext, 1 + invite_len)
    if len(plaintext) - key_offset != _PACKAGE_KEY_LENGTH:
        raise ValueError("Malformed trailing data in share link payload.")

    pkg_key = plaintext[key_offset:]
    invite_hash = _unpack_invite_hash(header, raw_invite)

    return {
        "version": 1,
        "invite_hash": invite_hash,
        "pkg_msg_id": pkg_msg_id,
        "pkg_key_b64": _urlsafe_b64encode(pkg_key),
        "pkg_key": pkg_key,
    }
