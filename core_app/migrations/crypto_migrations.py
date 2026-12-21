"""Cryptographic key migration hooks for backward-compatible reads down to v2.

Compatibility floor: v2.0.0.
- v2.0.0 local secure payload/session: PBKDF2-HMAC-SHA256 500000 iterations.
- v2.0.0 cloud DB snapshot/map: PBKDF2-HMAC-SHA256 100000 iterations, fixed salt b"TDRIVE_FIXED_SALT_V1".
- v2.0.0 file chunk/preview cache blob: SHA256(password + salt).

Current (v2.2+) format uses stronger/different derivation; legacy providers below
allow reading old v2.0.0 data and seamless rewrap to the current format.
"""

import base64
import functools
import hashlib
import inspect
import json
import logging
import os
import threading
import uuid
from typing import Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

_LEGACY_KEY_PROVIDERS: Dict[str, List[Callable[..., bytes]]] = {
    "local": [],
    "cloud_db": [],
    "file_chunk": [],
}

_V200_AUTO_BOOTSTRAPPED = False
_REGISTER_LOCK = threading.Lock()

# v2.0.0 legacy constants (kept only in migrations; do not use for new writes).
_V200_LOCAL_PBKDF2_ITERATIONS = 500_000
_V200_CLOUD_PBKDF2_ITERATIONS = 100_000
_V200_CLOUD_DB_SALT = b"TDRIVE_FIXED_SALT_V1"


def register_legacy_key_provider(scope: str, provider: Callable[..., bytes]) -> None:
    """Register a legacy fallback key-derivation callable for future v3+ -> v2 transitions."""
    if scope not in _LEGACY_KEY_PROVIDERS:
        raise ValueError(f"Unknown crypto migration scope: {scope!r}")
    with _REGISTER_LOCK:
        _LEGACY_KEY_PROVIDERS[scope].append(provider)


def clear_legacy_key_providers(scope: str | None = None) -> None:
    """Clear registered legacy key providers for one or all scopes without auto-repopulating."""
    global _V200_AUTO_BOOTSTRAPPED
    with _REGISTER_LOCK:
        if scope is None:
            for providers in _LEGACY_KEY_PROVIDERS.values():
                providers.clear()
        elif scope in _LEGACY_KEY_PROVIDERS:
            _LEGACY_KEY_PROVIDERS[scope].clear()
        # Prevent ensure_v200_legacy_key_providers_registered() from re-populating after an explicit clear.
        _V200_AUTO_BOOTSTRAPPED = True


def _provider_identity(provider: Callable[..., bytes]) -> str:
    return f"{provider.__module__}:{getattr(provider, '__qualname__', repr(provider))}"


def _register_provider_once(scope: str, provider: Callable[..., bytes]) -> None:
    existing = {_provider_identity(p) for p in _LEGACY_KEY_PROVIDERS.get(scope, ())}
    ident = _provider_identity(provider)
    if ident not in existing:
        _LEGACY_KEY_PROVIDERS[scope].append(provider)


@functools.lru_cache(maxsize=32)
def _derive_v200_local_pbkdf2_key(salt: bytes, machine_specific_pepper: bytes) -> bytes:
    """Cache v2.0.0 500k-iteration local PBKDF2-HMAC-SHA256 derivation."""
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_V200_LOCAL_PBKDF2_ITERATIONS,
        backend=default_backend(),
    )
    return kdf.derive(machine_specific_pepper)


def derive_v200_local_key(api_id: str) -> bytes:
    """Derive v2.0.0 local secure-data key (PBKDF2 500k, same salt/pepper/HWID inputs as current)."""
    from core_app.core import crypto_handler

    salt, machine_specific_pepper = crypto_handler.get_local_kdf_inputs(str(api_id))
    return _derive_v200_local_pbkdf2_key(salt, machine_specific_pepper)


@functools.lru_cache(maxsize=32)
def _derive_v200_cloud_db_pbkdf2_key(api_id_str: str) -> bytes:
    """Cache v2.0.0 100k-iteration cloud DB PBKDF2-HMAC-SHA256 derivation."""
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_V200_CLOUD_DB_SALT,
        iterations=_V200_CLOUD_PBKDF2_ITERATIONS,
        backend=default_backend(),
    )
    return kdf.derive(api_id_str.encode("utf-8"))


def derive_v200_cloud_db_key(api_id: str) -> bytes:
    """Derive v2.0.0 cloud DB/map key (PBKDF2 100k, fixed salt b'TDRIVE_FIXED_SALT_V1')."""
    return _derive_v200_cloud_db_pbkdf2_key(str(api_id))


def derive_v200_file_chunk_key(password: str, salt: str) -> bytes:
    """Derive v2.0.0 file chunk/preview-cache key (SHA256(password + salt))."""
    return hashlib.sha256((password + salt).encode()).digest()


def clear_legacy_key_caches() -> None:
    """Reset LRU caches for v2.0.0 legacy PBKDF2 key derivations."""
    _derive_v200_local_pbkdf2_key.cache_clear()
    _derive_v200_cloud_db_pbkdf2_key.cache_clear()


def register_v200_legacy_key_providers(*, force: bool = False) -> None:
    """Register v2.0.0 legacy crypto providers for local/cloud_db/file_chunk scopes (idempotent)."""
    global _V200_AUTO_BOOTSTRAPPED
    with _REGISTER_LOCK:
        _register_provider_once("local", derive_v200_local_key)
        _register_provider_once("cloud_db", derive_v200_cloud_db_key)
        _register_provider_once("file_chunk", derive_v200_file_chunk_key)
        _V200_AUTO_BOOTSTRAPPED = True


def ensure_v200_legacy_key_providers_registered() -> None:
    """Ensure v2.0.0 legacy key providers are registered once at bootstrap."""
    if _V200_AUTO_BOOTSTRAPPED:
        return
    register_v200_legacy_key_providers()


def _snapshot_providers(scope: str) -> List[Callable[..., bytes]]:
    with _REGISTER_LOCK:
        return list(_LEGACY_KEY_PROVIDERS.get(scope, ()))


def decrypt_with_migrations(
    encrypted_data: bytes,
    primary_key: bytes,
    scope: str,
    *key_args,
) -> bytes:
    """Decrypt AES-GCM payload with primary_key, falling back across registered v2+ key providers."""
    from core_app.core import crypto_handler

    ensure_v200_legacy_key_providers_registered()
    try:
        return crypto_handler.decrypt(encrypted_data, primary_key)
    except ValueError as primary_exc:
        last_exc: Exception = primary_exc
        for provider in _snapshot_providers(scope):
            try:
                inspect.signature(provider).bind(*key_args)
            except TypeError:
                continue
            fallback_key = provider(*key_args)
            if not fallback_key or fallback_key == primary_key:
                continue
            try:
                return crypto_handler.decrypt(encrypted_data, fallback_key)
            except ValueError as exc:
                last_exc = exc
        raise last_exc from None


def try_decrypt_legacy_secure_payload(
    iv: bytes,
    ciphertext: bytes,
    tag: bytes,
    api_id: str,
) -> bytes | None:
    """Attempt local AES-GCM credential decryption against registered v2+ legacy providers."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    ensure_v200_legacy_key_providers_registered()
    for provider in _snapshot_providers("local"):
        try:
            legacy_key = provider(api_id)
        except Exception:
            continue
        if not legacy_key:
            continue
        try:
            cipher = Cipher(algorithms.AES(legacy_key), modes.GCM(iv, tag), backend=default_backend())
            decryptor = cipher.decryptor()
            return decryptor.update(ciphertext) + decryptor.finalize()
        except InvalidTag:
            continue
    return None


def decrypt_secure_payload_with_status(encrypted_str: str, api_id: str) -> Tuple[Optional[dict], bool]:
    """Decrypt local secure payload and report whether a v2.0.0 legacy key was required.

    Returns (payload_dict_or_none, used_legacy).
    """
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    from core_app.core import crypto_handler

    ensure_v200_legacy_key_providers_registered()
    if not isinstance(encrypted_str, str) or not encrypted_str:
        return None, False

    api_id_str = str(api_id)
    try:
        encrypted_payload = base64.b64decode(encrypted_str.encode("utf-8"))
        if len(encrypted_payload) < 28:
            return None, False
        iv = encrypted_payload[:12]
        tag = encrypted_payload[-16:]
        ciphertext = encrypted_payload[12:-16]

        # Primary (current) key
        try:
            key = crypto_handler._get_encryption_key(api_id_str)
            cipher = Cipher(algorithms.AES(key), modes.GCM(iv, tag), backend=default_backend())
            decryptor = cipher.decryptor()
            plaintext = decryptor.update(ciphertext) + decryptor.finalize()
            parsed = json.loads(plaintext.decode("utf-8"))
            if isinstance(parsed, dict):
                return parsed, False
            return None, False
        except InvalidTag:
            pass

        # Legacy local providers (v2.0.0 etc.)
        for provider in _snapshot_providers("local"):
            try:
                legacy_key = provider(api_id_str)
            except Exception:
                continue
            if not legacy_key:
                continue
            try:
                cipher = Cipher(algorithms.AES(legacy_key), modes.GCM(iv, tag), backend=default_backend())
                decryptor = cipher.decryptor()
                plaintext = decryptor.update(ciphertext) + decryptor.finalize()
                parsed = json.loads(plaintext.decode("utf-8"))
                if isinstance(parsed, dict):
                    return parsed, True
                return None, False
            except InvalidTag:
                continue
        return None, False
    except (InvalidTag, ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as e:
        logger.warning(f"Failed to decrypt/migrate secure payload: {e}")
        return None, False


def _atomic_write_text(path: str, content: str) -> None:
    """Atomically write UTF-8 text file with fsync (best-effort durability)."""
    parent_dir = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent_dir, exist_ok=True)
    tmp_path = os.path.join(parent_dir, f".{os.path.basename(path)}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")
    replaced = False
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        replaced = True
    finally:
        if not replaced and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def migrate_secure_file_if_legacy(path: str, api_id: str) -> Optional[dict]:
    """Read a local secure file, decrypt (including v2.0.0 legacy), and atomically rewrap to current format.

    Returns decrypted payload dict, or None if unavailable/invalid.
    Original file is preserved when decryption fails.
    """
    from core_app.core import crypto_handler

    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            encrypted_data = f.read()
    except OSError as e:
        logger.warning(f"Failed reading secure file for migration ({path}): {e}")
        return None

    if not encrypted_data:
        return None

    data, used_legacy = decrypt_secure_payload_with_status(encrypted_data, str(api_id))
    if data is None:
        # Preserve original behavior for undecipherable files.
        return None

    if used_legacy:
        try:
            new_encrypted = crypto_handler.encrypt_secure_data(data, str(api_id))
            _atomic_write_text(path, new_encrypted)
            logger.info("Migrated legacy v2.0.0 secure file to current format: %s", path)
        except Exception as e:
            # Read succeeded; keep running with decrypted data but do not destroy original file.
            logger.warning(f"Failed to rewrap legacy secure file ({path}); using in-memory migrated data: {e}")

    return data


def migrate_info_json_if_legacy(path: str) -> Tuple[Optional[int], Optional[dict]]:
    """Read info.json, decrypt its secure_data_blob (with v2.0.0 fallback), and atomically rewrap if legacy.

    Returns (api_id_int, decrypted_dict) or (None, None) if missing/incomplete/undecipherable.
    """
    from core_app.core import crypto_handler

    if not os.path.exists(path):
        return None, None
    try:
        with open(path, "r", encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as e:
        logger.warning("Failed reading credentials file '%s': %s", path, e)
        return None, None

    if not isinstance(info, dict):
        logger.warning("Credentials file '%s' has invalid JSON structure.", path)
        return None, None

    api_id = info.get("api_id")
    encrypted_blob = info.get("secure_data_blob")
    if not (api_id and encrypted_blob) or isinstance(api_id, bool):
        logger.warning("Credentials file 'info.json' is incomplete.")
        return None, None

    try:
        api_id_int = int(api_id)
    except (TypeError, ValueError):
        logger.warning("Credentials file 'info.json' has invalid api_id.")
        return None, None

    decrypted_data, used_legacy = decrypt_secure_payload_with_status(encrypted_blob, str(api_id))
    if not decrypted_data:
        return None, None

    if used_legacy:
        try:
            migrated_blob = crypto_handler.encrypt_secure_data(decrypted_data, str(api_id))
            migrated_payload = {**info, "api_id": api_id, "secure_data_blob": migrated_blob}
            _atomic_write_text(path, json.dumps(migrated_payload))
            logger.info("Migrated legacy v2.0.0 info.json secure payload to current format.")
        except Exception as migrate_err:
            logger.warning("Loaded legacy info.json but failed to rewrap to current format: %s", migrate_err)

    return api_id_int, decrypted_data


def decrypt_secure_data_compat(encrypted_str: str, api_id: str) -> Optional[dict]:
    """Compatibility decrypt for local secure payloads (supports v2.0.0 legacy keys)."""
    data, _used_legacy = decrypt_secure_payload_with_status(encrypted_str, str(api_id))
    return data
