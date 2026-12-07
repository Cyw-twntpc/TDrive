"""Cryptographic key migration hooks for backward-compatible reads down to v2."""

import inspect
from typing import Callable, Dict, List

_LEGACY_KEY_PROVIDERS: Dict[str, List[Callable[..., bytes]]] = {
    "local": [],
    "cloud_db": [],
    "file_chunk": [],
}


def register_legacy_key_provider(scope: str, provider: Callable[..., bytes]) -> None:
    """Register a legacy fallback key-derivation callable for future v3+ -> v2 transitions."""
    if scope not in _LEGACY_KEY_PROVIDERS:
        raise ValueError(f"Unknown crypto migration scope: {scope!r}")
    _LEGACY_KEY_PROVIDERS[scope].append(provider)


def clear_legacy_key_providers(scope: str | None = None) -> None:
    """Clear registered legacy key providers for one or all scopes."""
    if scope is None:
        for providers in _LEGACY_KEY_PROVIDERS.values():
            providers.clear()
        return
    if scope in _LEGACY_KEY_PROVIDERS:
        _LEGACY_KEY_PROVIDERS[scope].clear()


def decrypt_with_migrations(
    encrypted_data: bytes,
    primary_key: bytes,
    scope: str,
    *key_args,
) -> bytes:
    """Decrypt AES-GCM payload with primary_key, falling back across registered v2+ key providers."""
    from core_app.core import crypto_handler

    try:
        return crypto_handler.decrypt(encrypted_data, primary_key)
    except ValueError as primary_exc:
        last_exc: Exception = primary_exc
        for provider in list(_LEGACY_KEY_PROVIDERS.get(scope, ())):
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
        raise last_exc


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

    for provider in list(_LEGACY_KEY_PROVIDERS.get("local", ())):
        legacy_key = provider(api_id)
        if not legacy_key:
            continue
        try:
            cipher = Cipher(algorithms.AES(legacy_key), modes.GCM(iv, tag), backend=default_backend())
            decryptor = cipher.decryptor()
            return decryptor.update(ciphertext) + decryptor.finalize()
        except InvalidTag:
            continue
    return None
