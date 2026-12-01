from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.backends import default_backend
from cryptography.exceptions import InvalidTag
import functools
import hashlib
import base64
import os
import json
import logging
import secrets
import machineid
import keyring

logger = logging.getLogger(__name__)

_KEYRING_SERVICE = 'TDrive'
_KEYRING_KEY = 'crypto_pepper'
_KEYRING_FALLBACK_HWID_KEY = 'crypto_fallback_hwid'
_HASH_BUFFER_SIZE = 1024 * 1024  # 1 MB streaming hash buffer

def _get_pepper() -> bytes:
    pepper = keyring.get_password(_KEYRING_SERVICE, _KEYRING_KEY)
    if pepper is None:
        pepper = secrets.token_hex(32)
        keyring.set_password(_KEYRING_SERVICE, _KEYRING_KEY, pepper)
    return pepper.encode('utf-8')

def _get_fallback_hwid() -> bytes:
    """Retrieves or persists a deterministic fallback HWID in OS keyring when machineid fails."""
    fallback_hwid = keyring.get_password(_KEYRING_SERVICE, _KEYRING_FALLBACK_HWID_KEY)
    if fallback_hwid is None:
        fallback_hwid = secrets.token_hex(32)
        keyring.set_password(_KEYRING_SERVICE, _KEYRING_FALLBACK_HWID_KEY, fallback_hwid)
    return fallback_hwid.encode('utf-8')

@functools.lru_cache(maxsize=32)
def _derive_pbkdf2_key(salt: bytes, machine_specific_pepper: bytes) -> bytes:
    """Cache 500k-iteration PBKDF2-HMAC-SHA256 derivation by (salt, pepper+hwid)."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=500000,
        backend=default_backend()
    )
    return kdf.derive(machine_specific_pepper)


def _get_encryption_key(api_id: str) -> bytes:
    """Generates a deterministic 32-byte key from api_id, pepper, and hardware ID."""
    salt = hashlib.sha256(f"tdrive-salt-{api_id}".encode()).digest()
    
    try:
        hwid = machineid.id().encode('utf-8')
    except Exception as e:
        logger.warning(f"Could not retrieve hardware ID, using persistent fallback. Error: {e}")
        hwid = _get_fallback_hwid()
    
    machine_specific_pepper = _get_pepper() + hwid
    return _derive_pbkdf2_key(salt, machine_specific_pepper)

@functools.lru_cache(maxsize=32)
def generate_key_from_api_id(api_id: str) -> bytes:
    """Generates a deterministic 32-byte AES key using ONLY the api_id and a fixed salt."""
    # Fixed salt for consistency across devices
    salt = b'TDRIVE_FIXED_SALT_V1'
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=100000,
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
    """Decrypts a base64 string back into a dictionary."""
    key = _get_encryption_key(str(api_id))
    try:
        encrypted_payload = base64.b64decode(encrypted_str.encode('utf-8'))
        iv = encrypted_payload[:12]
        tag = encrypted_payload[-16:]
        ciphertext = encrypted_payload[12:-16]

        cipher = Cipher(algorithms.AES(key), modes.GCM(iv, tag), backend=default_backend())
        decryptor = cipher.decryptor()
        
        plaintext = decryptor.update(ciphertext) + decryptor.finalize()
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
    """Derive a 32-byte AES key from high-entropy inputs.
    Input is a SHA256 hash (64 hex chars) which already has full entropy,
    so a single SHA256 pass is sufficient — no need for PBKDF2 stretching."""
    return hashlib.sha256((password + salt).encode()).digest()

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
    try:
        mv = memoryview(encrypted_data)
        iv = bytes(mv[:12])
        tag = bytes(mv[-16:])
        ciphertext = mv[12:-16]
        cipher = Cipher(algorithms.AES(key), modes.GCM(iv, tag), backend=default_backend())
        decryptor = cipher.decryptor()
        plaintext = decryptor.update(ciphertext) + decryptor.finalize()
        return plaintext
    except InvalidTag:
        raise ValueError("Decryption failed: The ciphertext is invalid or the key is incorrect. Data may be tampered with.")
