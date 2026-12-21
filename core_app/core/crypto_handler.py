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
import sys
import threading
import machineid
import keyring

logger = logging.getLogger(__name__)

_KEYRING_SERVICE = 'TDrive'
_KEYRING_KEY = 'crypto_pepper'
_KEYRING_FALLBACK_HWID_KEY = 'crypto_fallback_hwid'
_HASH_BUFFER_SIZE = 1024 * 1024  # 1 MB streaming hash buffer
PBKDF2_ITERATIONS = 600_000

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
    mig = sys.modules.get("core_app.migrations.crypto_migrations")
    if mig is not None and hasattr(mig, "clear_legacy_key_caches"):
        mig.clear_legacy_key_caches()


def _is_real_keyring() -> bool:
    return (
        keyring.get_password is _REAL_KEYRING_GET_PASSWORD
        and keyring.set_password is _REAL_KEYRING_SET_PASSWORD
    )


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
    encoded = pepper.encode('utf-8')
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
    return fallback_hwid.encode('utf-8')

@functools.lru_cache(maxsize=32)
def _derive_pbkdf2_key(salt: bytes, machine_specific_pepper: bytes) -> bytes:
    """Cache OWASP-recommended PBKDF2-HMAC-SHA256 derivation by (salt, pepper+hwid)."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
        backend=default_backend()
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
            hwid = machineid.id().encode('utf-8')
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

@functools.lru_cache(maxsize=32)
def generate_key_from_api_id(api_id: str) -> bytes:
    """Derive a deterministic 32-byte AES key with a domain-separated per-account salt."""
    salt = hashlib.sha256(f"tdrive-cloud-db-v2:{api_id}".encode("utf-8")).digest()
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
        backend=default_backend()
    )
    return kdf.derive(str(api_id).encode('utf-8'))


def encrypt_secure_data(data_dict: dict, api_id: str) -> str:
    """Encrypts data using AES-GCM; returns base64(iv + ciphertext + tag)."""
    key = _get_encryption_key(str(api_id))
    plaintext = json.dumps(data_dict).encode('utf-8')
    
    iv = os.urandom(12)
    cipher = Cipher(algorithms.AES(key), modes.GCM(iv), backend=default_backend())
    encryptor = cipher.encryptor()
    
    ciphertext = encryptor.update(plaintext) + encryptor.finalize()
    tag = encryptor.tag
    
    encrypted_payload = iv + ciphertext + tag
    return base64.b64encode(encrypted_payload).decode('utf-8')

def decrypt_secure_data(encrypted_str: str, api_id: str) -> dict | None:
    """Decrypts a base64 credential payload, delegating legacy fallback to core_app.migrations."""
    api_id_str = str(api_id)
    key = _get_encryption_key(api_id_str)
    try:
        encrypted_payload = base64.b64decode(encrypted_str.encode('utf-8'))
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

        return json.loads(plaintext.decode('utf-8'))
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

def encrypt(plaintext: bytes, key: bytes) -> bytes:
    iv = os.urandom(12)
    cipher = Cipher(algorithms.AES(key), modes.GCM(iv), backend=default_backend())
    encryptor = cipher.encryptor()
    out = bytearray(12 + len(plaintext) + 16)
    mv = memoryview(out)
    mv[:12] = iv
    written = encryptor.update_into(plaintext, mv[12:])
    encryptor.finalize()
    mv[12 + written:12 + written + 16] = encryptor.tag
    return bytes(out)

def decrypt(encrypted_data: bytes, key: bytes) -> bytes:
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
        raise ValueError("Decryption failed: The ciphertext is invalid or the key is incorrect. Data may be tampered with.") from exc
