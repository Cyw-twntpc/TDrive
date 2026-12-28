from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.backends import default_backend
from cryptography.exceptions import InvalidTag
import functools
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import struct
import sys
import threading
import machineid
import keyring
from typing import Optional

logger = logging.getLogger(__name__)

_KEYRING_SERVICE = "TDrive"
_KEYRING_KEY = "crypto_pepper"
_KEYRING_FALLBACK_HWID_KEY = "crypto_fallback_hwid"
_HASH_BUFFER_SIZE = 1024 * 1024  # 1 MB streaming hash buffer
PBKDF2_ITERATIONS = 600_000

# Framed 512 KB sub-block AES-256-GCM format for video head/tail streaming chunks.
SUBBLOCK_MAGIC: bytes = b"TD512\x01"
SUBBLOCK_HEADER_SIZE: int = 16
SUBBLOCK_PLAINTEXT_SIZE: int = 512 * 1024
SUBBLOCK_OVERHEAD: int = 28  # 12-byte IV + 16-byte GCM tag per sub-block
_SUBBLOCK_HEADER_STRUCT = struct.Struct("!6sHII")
_SUBBLOCK_MIN_BLOCK_SIZE: int = 4096
_SUBBLOCK_MAX_BLOCK_SIZE: int = 8 * 1024 * 1024

_REAL_KEYRING_GET_PASSWORD = keyring.get_password
_REAL_KEYRING_SET_PASSWORD = keyring.set_password
_REAL_MACHINEID_ID = machineid.id
_KEY_CACHE_LOCK = threading.Lock()
_cached_pepper: bytes | None = None
_cached_hwid: bytes | None = None


def clear_key_caches() -> None:
    """Reset process-level pepper/HWID and PBKDF2 caches (intended for tests or rotation)."""
    global _cached_pepper, _cached_hwid
    with _KEY_CACHE_LOCK:
        _cached_pepper = None
        _cached_hwid = None
    _derive_pbkdf2_key.cache_clear()
    generate_key_from_api_id.cache_clear()
    generate_cloud_db_key.cache_clear()
    mig = sys.modules.get("core_app.migrations.crypto_migrations")
    if mig is not None and hasattr(mig, "clear_legacy_key_caches"):
        mig.clear_legacy_key_caches()


def _is_real_keyring() -> bool:
    return keyring.get_password is _REAL_KEYRING_GET_PASSWORD and keyring.set_password is _REAL_KEYRING_SET_PASSWORD


def _get_pepper() -> bytes:
    global _cached_pepper
    use_cache = _is_real_keyring()
    if use_cache:
        with _KEY_CACHE_LOCK:
            if _cached_pepper is not None:
                return _cached_pepper
    pepper = keyring.get_password(_KEYRING_SERVICE, _KEYRING_KEY)
    if pepper is None:
        pepper = secrets.token_hex(32)
        keyring.set_password(_KEYRING_SERVICE, _KEYRING_KEY, pepper)
    encoded = pepper.encode("utf-8")
    if use_cache:
        with _KEY_CACHE_LOCK:
            if _cached_pepper is None:
                _cached_pepper = encoded
            return _cached_pepper
    return encoded


def _get_fallback_hwid() -> bytes:
    """Retrieves or persists a deterministic fallback HWID in OS keyring when machineid fails."""
    fallback_hwid = keyring.get_password(_KEYRING_SERVICE, _KEYRING_FALLBACK_HWID_KEY)
    if fallback_hwid is None:
        fallback_hwid = secrets.token_hex(32)
        keyring.set_password(_KEYRING_SERVICE, _KEYRING_FALLBACK_HWID_KEY, fallback_hwid)
    return fallback_hwid.encode("utf-8")


@functools.lru_cache(maxsize=32)
def _derive_pbkdf2_key(salt: bytes, machine_specific_pepper: bytes) -> bytes:
    """Cache OWASP-recommended PBKDF2-HMAC-SHA256 derivation by (salt, pepper+hwid)."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=salt, iterations=PBKDF2_ITERATIONS, backend=default_backend()
    )
    return kdf.derive(machine_specific_pepper)


def get_local_kdf_inputs(api_id: str) -> tuple[bytes, bytes]:
    """Return (salt, machine_specific_pepper) for local PBKDF2 key derivation."""
    global _cached_hwid
    salt = hashlib.sha256(f"tdrive-salt-{api_id}".encode()).digest()

    use_hwid_cache = _is_real_keyring() and (machineid.id is _REAL_MACHINEID_ID)
    hwid: bytes | None = None
    if use_hwid_cache:
        with _KEY_CACHE_LOCK:
            hwid = _cached_hwid

    if hwid is None:
        try:
            hwid = machineid.id().encode("utf-8")
        except Exception as e:
            logger.warning(f"Could not retrieve hardware ID, using persistent fallback. Error: {e}")
            hwid = _get_fallback_hwid()
        if use_hwid_cache:
            with _KEY_CACHE_LOCK:
                if _cached_hwid is None:
                    _cached_hwid = hwid
                else:
                    hwid = _cached_hwid

    machine_specific_pepper = _get_pepper() + hwid
    return salt, machine_specific_pepper


def _get_encryption_key(api_id: str) -> bytes:
    """Generates a deterministic 32-byte key from api_id, pepper, and hardware ID."""
    salt, machine_specific_pepper = get_local_kdf_inputs(api_id)
    return _derive_pbkdf2_key(salt, machine_specific_pepper)


def get_local_encryption_key(api_id: str) -> bytes:
    """Public accessor for the machine-bound local AES-256 key (api_id + pepper + HWID)."""
    return _get_encryption_key(str(api_id))


@functools.lru_cache(maxsize=32)
def generate_key_from_api_id(api_id: str) -> bytes:
    """Derive a deterministic 32-byte AES key with a domain-separated per-account salt."""
    salt = hashlib.sha256(f"tdrive-cloud-db-v2:{api_id}".encode("utf-8")).digest()
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=salt, iterations=PBKDF2_ITERATIONS, backend=default_backend()
    )
    return kdf.derive(str(api_id).encode("utf-8"))


@functools.lru_cache(maxsize=32)
def generate_cloud_db_key(api_id: str, custom_password: Optional[str] = None) -> bytes:
    """Derive the cloud DB AES key, using a custom password KDF when provided (empty/None = legacy key)."""
    if not custom_password:
        return generate_key_from_api_id(str(api_id))
    salt = hashlib.sha256(f"tdrive-cloud-db-custom-v1:{api_id}".encode("utf-8")).digest()
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(), length=32, salt=salt, iterations=PBKDF2_ITERATIONS, backend=default_backend()
    )
    return kdf.derive(f"{api_id}:{custom_password}".encode("utf-8"))


def encrypt_secure_data(data_dict: dict, api_id: str) -> str:
    """Encrypts data using AES-GCM; returns base64(iv + ciphertext + tag)."""
    key = _get_encryption_key(str(api_id))
    plaintext = json.dumps(data_dict).encode("utf-8")

    iv = os.urandom(12)
    cipher = Cipher(algorithms.AES(key), modes.GCM(iv), backend=default_backend())
    encryptor = cipher.encryptor()

    ciphertext = encryptor.update(plaintext) + encryptor.finalize()
    tag = encryptor.tag

    encrypted_payload = iv + ciphertext + tag
    return base64.b64encode(encrypted_payload).decode("utf-8")


def decrypt_secure_data(encrypted_str: str, api_id: str) -> dict | None:
    """Decrypts a base64 credential payload, delegating legacy fallback to core_app.migrations."""
    api_id_str = str(api_id)
    key = _get_encryption_key(api_id_str)
    try:
        encrypted_payload = base64.b64decode(encrypted_str.encode("utf-8"))
        if len(encrypted_payload) < 28:
            raise ValueError("Encrypted credential payload too short.")
        iv = encrypted_payload[:12]
        tag = encrypted_payload[-16:]
        ciphertext = encrypted_payload[12:-16]

        try:
            cipher = Cipher(algorithms.AES(key), modes.GCM(iv, tag), backend=default_backend())
            decryptor = cipher.decryptor()
            plaintext = decryptor.update(ciphertext) + decryptor.finalize()
        except InvalidTag:
            from core_app.migrations import try_decrypt_legacy_secure_payload

            migrated_plaintext = try_decrypt_legacy_secure_payload(iv, ciphertext, tag, api_id_str)
            if migrated_plaintext is None:
                raise
            plaintext = migrated_plaintext

        return json.loads(plaintext.decode("utf-8"))
    except (InvalidTag, ValueError, TypeError, json.JSONDecodeError) as e:
        logger.warning(f"Failed to decrypt user credentials: {e}")
        return None


def hash_data(data_source: str) -> str:
    """Computes SHA256 hash of a file."""
    sha256_hash = hashlib.sha256()
    with open(data_source, "rb") as f:
        for byte_block in iter(lambda: f.read(_HASH_BUFFER_SIZE), b""):
            sha256_hash.update(byte_block)
    return sha256_hash.hexdigest()


def hash_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def generate_key(password: str, salt: str) -> bytes:
    """Derive a 32-byte domain-separated HMAC-SHA256 key avoiding concatenation ambiguity."""
    return hmac.new(
        salt.encode("utf-8"),
        b"tdrive-file-key-v2:" + password.encode("utf-8"),
        hashlib.sha256,
    ).digest()


def encrypt_subblocked(plaintext: bytes, key: bytes, block_size: int = SUBBLOCK_PLAINTEXT_SIZE) -> bytes:
    """Encrypt plaintext into a 512 KB sub-block framed AES-256-GCM payload for progressive streaming."""
    if not isinstance(plaintext, (bytes, bytearray, memoryview)):
        raise TypeError("plaintext must be bytes-like")
    if (
        not isinstance(block_size, int)
        or isinstance(block_size, bool)
        or not (_SUBBLOCK_MIN_BLOCK_SIZE <= block_size <= _SUBBLOCK_MAX_BLOCK_SIZE)
    ):
        raise ValueError(f"block_size must be between {_SUBBLOCK_MIN_BLOCK_SIZE} and {_SUBBLOCK_MAX_BLOCK_SIZE} bytes")
    mv_plain = memoryview(plaintext)
    plaintext_total = len(mv_plain)
    num_blocks = (plaintext_total + block_size - 1) // block_size if plaintext_total > 0 else 0
    out = bytearray(SUBBLOCK_HEADER_SIZE + num_blocks * SUBBLOCK_OVERHEAD + plaintext_total)
    _SUBBLOCK_HEADER_STRUCT.pack_into(out, 0, SUBBLOCK_MAGIC, 1, block_size, plaintext_total)

    write_offset = SUBBLOCK_HEADER_SIZE
    for index in range(num_blocks):
        start = index * block_size
        end = min(start + block_size, plaintext_total)
        plain_slice = mv_plain[start:end]
        plain_len = end - start
        iv = os.urandom(12)
        aad = struct.pack("!6sII", SUBBLOCK_MAGIC, index, plain_len)
        cipher = Cipher(algorithms.AES(key), modes.GCM(iv), backend=default_backend())
        encryptor = cipher.encryptor()
        encryptor.authenticate_additional_data(aad)
        ciphertext = encryptor.update(plain_slice) + encryptor.finalize()
        tag = encryptor.tag
        out[write_offset : write_offset + 12] = iv
        out[write_offset + 12 : write_offset + 12 + plain_len] = ciphertext
        out[write_offset + 12 + plain_len : write_offset + 12 + plain_len + 16] = tag
        write_offset += plain_len + SUBBLOCK_OVERHEAD
    return bytes(out)


def is_subblocked_payload(data: bytes | bytearray | memoryview) -> bool:
    """Return True when payload starts with the TD512 sub-block framing magic."""
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < SUBBLOCK_HEADER_SIZE:
        return False
    return bytes(memoryview(data)[:6]) == SUBBLOCK_MAGIC


def parse_subblocked_header(data: bytes | bytearray | memoryview) -> tuple[int, int, int]:
    """Validate and unpack the 16-byte sub-block payload header into (version, block_size, plaintext_total_size)."""
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < SUBBLOCK_HEADER_SIZE:
        raise ValueError("Sub-blocked payload is shorter than its header.")
    magic, version, block_size, plaintext_total_size = _SUBBLOCK_HEADER_STRUCT.unpack_from(memoryview(data), 0)
    if magic != SUBBLOCK_MAGIC:
        raise ValueError("Invalid sub-blocked payload magic.")
    if version != 1:
        raise ValueError(f"Unsupported sub-blocked payload version: {version}")
    if not (_SUBBLOCK_MIN_BLOCK_SIZE <= block_size <= _SUBBLOCK_MAX_BLOCK_SIZE):
        raise ValueError(f"Invalid sub-blocked block size: {block_size}")
    return version, block_size, plaintext_total_size


def _decrypt_subblock_frame_raw(
    frame: bytes | bytearray | memoryview,
    key: bytes,
    subblock_index: int,
    expected_plain_len: int,
) -> bytes:
    """Decrypt a standalone sub-block frame (12B IV + ciphertext + 16B tag) with AAD binding."""
    frame_len = expected_plain_len + SUBBLOCK_OVERHEAD
    if len(frame) != frame_len:
        raise ValueError("Sub-block frame length mismatch.")
    mv = memoryview(frame)
    iv = bytes(mv[:12])
    ciphertext = mv[12 : 12 + expected_plain_len]
    tag = bytes(mv[12 + expected_plain_len : frame_len])
    aad = struct.pack("!6sII", SUBBLOCK_MAGIC, subblock_index, expected_plain_len)
    try:
        cipher = Cipher(algorithms.AES(key), modes.GCM(iv, tag), backend=default_backend())
        decryptor = cipher.decryptor()
        decryptor.authenticate_additional_data(aad)
        return decryptor.update(ciphertext) + decryptor.finalize()
    except InvalidTag as exc:
        raise ValueError("Decryption failed: invalid sub-block ciphertext or key.") from exc


def decrypt_subblock_frame_bytes(
    frame: bytes | bytearray | memoryview,
    key: bytes,
    subblock_index: int,
    expected_plain_len: int,
) -> bytes:
    """Decrypt one standalone sub-block frame read directly from disk without padding earlier bytes."""
    if not isinstance(subblock_index, int) or isinstance(subblock_index, bool) or subblock_index < 0:
        raise ValueError("Invalid sub-block index.")
    if not isinstance(expected_plain_len, int) or isinstance(expected_plain_len, bool) or expected_plain_len < 0:
        raise ValueError("Invalid sub-block plaintext length.")
    return _decrypt_subblock_frame_raw(frame, key, subblock_index, expected_plain_len)


def _decrypt_subblock_frame(
    encrypted_data: bytes | bytearray | memoryview,
    key: bytes,
    block_size: int,
    plaintext_total_size: int,
    subblock_index: int,
) -> bytes:
    """Decrypt exactly one validated sub-block frame and return its plaintext slice."""
    if not isinstance(subblock_index, int) or isinstance(subblock_index, bool) or subblock_index < 0:
        raise ValueError("Invalid sub-block index.")
    num_blocks = (plaintext_total_size + block_size - 1) // block_size if plaintext_total_size > 0 else 0
    if subblock_index >= num_blocks:
        raise ValueError(f"Sub-block index {subblock_index} out of range for {num_blocks} sub-blocks.")
    plain_offset = subblock_index * block_size
    expected_plain_len = min(block_size, plaintext_total_size - plain_offset)
    frame_offset = SUBBLOCK_HEADER_SIZE + subblock_index * (block_size + SUBBLOCK_OVERHEAD)
    frame_len = expected_plain_len + SUBBLOCK_OVERHEAD
    total_len = len(encrypted_data)
    if frame_offset + frame_len > total_len:
        raise ValueError("Sub-block frame extends past payload end.")
    mv = memoryview(encrypted_data)
    return _decrypt_subblock_frame_raw(
        mv[frame_offset : frame_offset + frame_len], key, subblock_index, expected_plain_len
    )


def decrypt_subblocked(encrypted_data: bytes, key: bytes) -> bytes:
    """Validate and decrypt a full sub-block framed payload sequentially into plaintext bytes."""
    _version, block_size, plaintext_total_size = parse_subblocked_header(encrypted_data)
    num_blocks = (plaintext_total_size + block_size - 1) // block_size if plaintext_total_size > 0 else 0
    expected_len = SUBBLOCK_HEADER_SIZE + num_blocks * SUBBLOCK_OVERHEAD + plaintext_total_size
    if len(encrypted_data) != expected_len:
        raise ValueError(f"Sub-blocked payload length mismatch: expected {expected_len}, got {len(encrypted_data)}.")
    if num_blocks == 0:
        return b""
    plaintext = bytearray(plaintext_total_size)
    write_offset = 0
    for index in range(num_blocks):
        plain_slice = _decrypt_subblock_frame(encrypted_data, key, block_size, plaintext_total_size, index)
        plaintext[write_offset : write_offset + len(plain_slice)] = plain_slice
        write_offset += len(plain_slice)
    return bytes(plaintext)


def decrypt_subblock_at(encrypted_data: bytes, key: bytes, subblock_index: int) -> bytes:
    """Decrypt a single sub-block frame at subblock_index using O(1) frame offset math."""
    _version, block_size, plaintext_total_size = parse_subblocked_header(encrypted_data)
    return _decrypt_subblock_frame(encrypted_data, key, block_size, plaintext_total_size, subblock_index)


def encrypt(plaintext: bytes, key: bytes) -> bytes:
    iv = os.urandom(12)
    cipher = Cipher(algorithms.AES(key), modes.GCM(iv), backend=default_backend())
    encryptor = cipher.encryptor()
    out = bytearray(12 + len(plaintext) + 16)
    mv = memoryview(out)
    mv[:12] = iv
    written = encryptor.update_into(plaintext, mv[12:])
    encryptor.finalize()
    mv[12 + written : 12 + written + 16] = encryptor.tag
    return bytes(out)


def decrypt(encrypted_data: bytes, key: bytes) -> bytes:
    if is_subblocked_payload(encrypted_data):
        try:
            return decrypt_subblocked(encrypted_data, key)
        except ValueError:
            # The 6-byte magic may theoretically collide with a legacy single-blob random IV.
            pass
    if not isinstance(encrypted_data, (bytes, bytearray, memoryview)) or len(encrypted_data) < 28:
        raise ValueError("Decryption failed: Encrypted payload is shorter than minimum AES-GCM overhead (28 bytes).")
    try:
        mv = memoryview(encrypted_data)
        iv = bytes(mv[:12])
        tag = bytes(mv[-16:])
        ciphertext = mv[12:-16]
        cipher = Cipher(algorithms.AES(key), modes.GCM(iv, tag), backend=default_backend())
        decryptor = cipher.decryptor()
        plaintext = decryptor.update(ciphertext) + decryptor.finalize()
        return plaintext
    except InvalidTag as exc:
        raise ValueError(
            "Decryption failed: The ciphertext is invalid or the key is incorrect. Data may be tampered with."
        ) from exc
