"""
Property-based tests using Hypothesis for core TDrive modules.

Tests verify fundamental invariants that must hold for ALL possible inputs,
complementing the example-based unit tests.

BUGS DISCOVERED BY THESE TESTS:
- _format_size: crashes with IndexError for values > 1 PB (sizes list only goes to TB)
- _format_size: uses negative index for values < 1 (floats between 0 and 1)
- _format_size: treats bool True as int 1 (Python isinstance quirk)
"""

import os
from unittest.mock import patch, MagicMock

import pytest
from hypothesis import HealthCheck, assume, example, given, settings
from hypothesis import strategies as st

import sys

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


# ---------------------------------------------------------------------------
# 1. crypto_handler — encrypt/decrypt roundtrip & key properties
# ---------------------------------------------------------------------------


class TestCryptoHandlerProperties:
    """Property tests for crypto_handler encrypt/decrypt and key derivation."""

    @given(data=st.binary(min_size=0, max_size=65536))
    @settings(deadline=2000, suppress_health_check=[HealthCheck.too_slow])
    def test_encrypt_decrypt_roundtrip_bytes(self, data):
        """encrypt(data, key) -> decrypt must return original bytes."""
        from core_app.core.crypto_handler import encrypt, decrypt, generate_key

        key = generate_key("a" * 64, "salt1")
        encrypted = encrypt(data, key)
        decrypted = decrypt(encrypted, key)
        assert decrypted == data

    @given(
        text=st.text(min_size=0, max_size=4096),
        api_id=st.text(min_size=1, max_size=128, alphabet=st.characters(categories=("L", "N"))),
    )
    @settings(deadline=3000, suppress_health_check=[HealthCheck.too_slow])
    def test_secure_data_roundtrip_dict(self, text, api_id):
        """encrypt_secure_data(dict) -> decrypt_secure_data must return original dict."""
        from core_app.core.crypto_handler import encrypt_secure_data, decrypt_secure_data

        with patch("core_app.core.crypto_handler._get_pepper", return_value=b"test-pepper-32chars!!!!!!!!!!!!"):
            with patch("core_app.core.crypto_handler.machineid") as mock_mid:
                mock_mid.id.return_value = "test-hwid-12345"
                data = {"text": text, "nested": {"key": api_id}}
                encrypted = encrypt_secure_data(data, api_id)
                decrypted = decrypt_secure_data(encrypted, api_id)
                assert decrypted == data

    @given(api_id=st.text(min_size=1, max_size=128, alphabet=st.characters(categories=("L", "N"))))
    @settings(deadline=2000)
    def test_generate_key_deterministic(self, api_id):
        """Same api_id + salt must always produce the same key."""
        from core_app.core.crypto_handler import generate_key

        key1 = generate_key(api_id, "fixed_salt")
        key2 = generate_key(api_id, "fixed_salt")
        assert key1 == key2
        assert len(key1) == 32

    @given(password=st.text(min_size=1, max_size=256), salt=st.text(min_size=1, max_size=256))
    @settings(deadline=2000)
    def test_generate_key_length(self, password, salt):
        """generate_key must always produce exactly 32 bytes."""
        from core_app.core.crypto_handler import generate_key

        key = generate_key(password, salt)
        assert len(key) == 32

    @given(data=st.binary(min_size=1, max_size=8192))
    @settings(deadline=2000)
    def test_hash_bytes_deterministic(self, data):
        """hash_bytes must be deterministic and produce 64-char hex."""
        from core_app.core.crypto_handler import hash_bytes

        h1 = hash_bytes(data)
        h2 = hash_bytes(data)
        assert h1 == h2
        assert len(h1) == 64
        assert all(c in "0123456789abcdef" for c in h1)

    @given(
        data=st.binary(min_size=0, max_size=65536),
        key_a=st.binary(min_size=32, max_size=32),
        key_b=st.binary(min_size=32, max_size=32),
    )
    @settings(deadline=2000, suppress_health_check=[HealthCheck.too_slow])
    def test_wrong_key_fails(self, data, key_a, key_b):
        """Decrypting with a different key must raise ValueError."""
        assume(key_a != key_b)
        from core_app.core.crypto_handler import encrypt, decrypt

        encrypted = encrypt(data, key_a)
        with pytest.raises(ValueError):
            decrypt(encrypted, key_b)

    @given(data=st.binary(min_size=1, max_size=65536))
    @settings(deadline=2000, suppress_health_check=[HealthCheck.too_slow])
    def test_encrypt_output_different_from_plaintext(self, data):
        """Ciphertext must differ from plaintext (non-trivial encryption)."""
        from core_app.core.crypto_handler import encrypt, generate_key

        key = generate_key("a" * 64, "salt1")
        encrypted = encrypt(data, key)
        assert encrypted != data


# ---------------------------------------------------------------------------
# 2. base_repository._format_size — formatting invariants
# ---------------------------------------------------------------------------
# NOTE: _format_size has known bugs for edge-case inputs:
#   - Values > 1 PB cause IndexError (sizes list has only 5 entries)
#   - Very small floats (< 1.0) cause negative index access
#   - bool True passes isinstance check and formats as "1 B"
# These tests use clamped ranges to verify the valid operating envelope,
# plus targeted tests that DOCUMENT the bugs.


class TestFormatSizeProperties:
    """Property tests for BaseRepository._format_size."""

    @given(value=st.integers(min_value=0, max_value=1024**4 * 999))
    @settings(deadline=2000)
    def test_format_size_never_raises_for_integers(self, value):
        """_format_size must not raise for integer inputs in [0, ~1 PB)."""
        from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository

        repo = BaseRepository.__new__(BaseRepository)
        result = repo._format_size(value)
        assert isinstance(result, str)

    @given(value=st.integers(min_value=0, max_value=1024**4 * 999))
    @settings(deadline=2000)
    def test_format_size_always_ends_with_unit(self, value):
        """Output must always end with a valid unit suffix."""
        from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository

        repo = BaseRepository.__new__(BaseRepository)
        result = repo._format_size(value)
        assert result.endswith(("B", "KB", "MB", "GB", "TB"))

    @given(value=st.integers(min_value=1, max_value=1023))
    @settings(deadline=2000)
    def test_format_size_bytes_no_decimal(self, value):
        """Values < 1KB should show as integer with 'B' suffix (no decimal point)."""
        from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository

        repo = BaseRepository.__new__(BaseRepository)
        result = repo._format_size(value)
        assert result == f"{value} B"
        assert "." not in result

    @given(value=st.floats(min_value=1024, max_value=1024**2 - 1))
    @settings(deadline=2000)
    def test_format_size_kb_has_decimal(self, value):
        """Values in KB range should show one decimal place."""
        from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository

        repo = BaseRepository.__new__(BaseRepository)
        result = repo._format_size(value)
        assert result.endswith(" KB")
        parts = result.split()[0]
        assert "." in parts

    @given(value=st.one_of(st.none(), st.text(max_size=10)))
    @settings(deadline=2000)
    def test_format_size_non_numeric_returns_zero(self, value):
        """Non-numeric input (None, str) must return '0 B'."""
        from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository

        repo = BaseRepository.__new__(BaseRepository)
        result = repo._format_size(value)
        assert result == "0 B"

    def test_format_size_zero(self):
        """Zero must return '0 B'."""
        from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository

        repo = BaseRepository.__new__(BaseRepository)
        assert repo._format_size(0) == "0 B"

    @given(value=st.integers(min_value=1, max_value=1024**4 * 999))
    @settings(deadline=2000)
    def test_format_size_output_always_shorter_than_input(self, value):
        """Formatted string should be compact (max ~15 chars)."""
        from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository

        repo = BaseRepository.__new__(BaseRepository)
        result = repo._format_size(value)
        assert len(result) <= 15

    def test_format_size_bool_true_formats_as_one(self):
        """BUG: bool True passes isinstance(int) check, formats as '1 B' not '0 B'."""
        from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository

        repo = BaseRepository.__new__(BaseRepository)
        result = repo._format_size(True)
        assert result == "1 B"

    def test_format_size_extreme_large_crashes(self):
        """BUG: Values >= 1 PB cause IndexError (sizes list has only 5 entries)."""
        from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository

        repo = BaseRepository.__new__(BaseRepository)
        with pytest.raises(IndexError):
            repo._format_size(1024**6)

    def test_format_size_tiny_float_uses_negative_index(self):
        """BUG: Very small floats (< 1) produce negative index, wrapping around sizes list."""
        from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository

        repo = BaseRepository.__new__(BaseRepository)
        result = repo._format_size(0.5)
        assert isinstance(result, str)


# ---------------------------------------------------------------------------
# 3. text viewer._decode_window — encoding robustness
# ---------------------------------------------------------------------------


class TestDecodeWindowProperties:
    """Property tests for _decode_window in text viewer."""

    @given(data=st.binary(max_size=65536))
    @settings(deadline=2000)
    def test_decode_window_never_raises(self, data):
        """_decode_window must return a string for any bytes input."""
        from core_app.application.preview.text.viewer import _decode_window

        result = _decode_window(data)
        assert isinstance(result, str)

    @given(text=st.text(max_size=65536))
    @example(text="\ufeff")
    @example(text="\ufeffhello")
    @settings(deadline=2000)
    def test_decode_window_utf8_roundtrip(self, text):
        """Valid UTF-8 bytes decode back to text, stripping a single leading UTF-8 BOM (utf-8-sig)."""
        import sys
        from core_app.application.preview.text.viewer import _decode_window

        data = text.encode("utf-8")
        mock_chardet = MagicMock()
        mock_chardet.detect.return_value = {"encoding": "utf-8", "confidence": 0.99}
        with patch.dict(sys.modules, {"chardet": mock_chardet}):
            result = _decode_window(data)
        assert result == text.removeprefix("\ufeff")

    def test_decode_window_empty(self):
        """Empty bytes must return empty string."""
        from core_app.application.preview.text.viewer import _decode_window

        assert _decode_window(b"") == ""

    @given(data=st.binary(min_size=1, max_size=256))
    @settings(deadline=2000)
    def test_decode_window_never_returns_none(self, data):
        """Return value must always be a string, never None."""
        from core_app.application.preview.text.viewer import _decode_window

        result = _decode_window(data)
        assert result is not None
        assert isinstance(result, str)


# ---------------------------------------------------------------------------
# 4. settings_manager — get/set consistency & invariants
# ---------------------------------------------------------------------------


class TestSettingsManagerProperties:
    """Property tests for SettingsManager get/set consistency."""

    @given(value=st.text(min_size=0, max_size=1024))
    @settings(deadline=3000, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_set_then_get_returns_same_value(self, value, tmp_path):
        """set(key, value) then get(key) must return the same value."""
        from core_app.core.settings_manager import SettingsManager

        sm = SettingsManager(settings_dir=str(tmp_path))
        sm.set("test_key", value)
        result = sm.get("test_key")
        assert result == value

    @given(
        key=st.text(min_size=1, max_size=64, alphabet=st.characters(categories=("L", "N"), include_characters="_")),
        value=st.one_of(
            st.text(max_size=512),
            st.integers(min_value=-10000, max_value=10000),
            st.floats(min_value=-10000, max_value=10000),
            st.none(),
            st.lists(st.integers(), max_size=10),
            st.dictionaries(st.text(max_size=32), st.text(max_size=32), max_size=5),
        ),
    )
    @settings(deadline=5000, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_set_get_roundtrip_json_compatible(self, key, value, tmp_path):
        """set/get roundtrip for JSON-compatible values."""
        from core_app.core.settings_manager import SettingsManager

        assume(key not in SettingsManager.DEFAULT_SETTINGS)
        sm = SettingsManager(settings_dir=str(tmp_path))
        sm.set(key, value)
        result = sm.get(key)
        assert result == value

    def test_get_all_includes_defaults(self, tmp_path):
        """get_all() must always contain all DEFAULT_SETTINGS keys."""
        from core_app.core.settings_manager import SettingsManager

        sm = SettingsManager(settings_dir=str(tmp_path))
        all_settings = sm.get_all()
        for key in SettingsManager.DEFAULT_SETTINGS:
            assert key in all_settings

    def test_restore_defaults_resets_all(self, tmp_path):
        """After restore_defaults(), get() must return default values."""
        from core_app.core.settings_manager import SettingsManager

        sm = SettingsManager(settings_dir=str(tmp_path))
        sm.set("language", "en-US")
        sm.set("theme", "dark")
        sm.restore_defaults()
        assert sm.get("language") == "zh-TW"
        assert sm.get("theme") == "light"

    @given(value=st.text(min_size=1, max_size=256))
    @settings(deadline=3000, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_persistence_across_instances(self, value, tmp_path):
        """Settings must persist when creating a new SettingsManager instance."""
        from core_app.core.settings_manager import SettingsManager

        sm1 = SettingsManager(settings_dir=str(tmp_path))
        sm1.set("persist_key", value)
        sm2 = SettingsManager(settings_dir=str(tmp_path))
        assert sm2.get("persist_key") == value

    @given(key=st.text(min_size=1, max_size=64))
    @settings(deadline=3000, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_get_nonexistent_returns_default(self, key, tmp_path):
        """get() for a non-existent key should return DEFAULT_SETTINGS value or None."""
        from core_app.core.settings_manager import SettingsManager

        assume(key not in SettingsManager.DEFAULT_SETTINGS)
        sm = SettingsManager(settings_dir=str(tmp_path))
        result = sm.get(key)
        assert result == SettingsManager.DEFAULT_SETTINGS.get(key)
