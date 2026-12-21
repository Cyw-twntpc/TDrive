"""
Unit tests for core bit-packing global message ID utils in core_app.core.utils:
- encode_global_msg_id
- decode_global_msg_id
"""

import pytest
from core_app.core.utils import encode_global_msg_id, decode_global_msg_id


class TestGlobalMsgIdUtils:
    def test_group_index_zero_or_negative_raises_value_error(self):
        """Verify that group_index=0 or negative raises ValueError (Zero Backward Compatibility)."""
        for invalid_idx in [0, -1, -100]:
            with pytest.raises(ValueError, match="must be a positive integer >= 1"):
                encode_global_msg_id(invalid_idx, 500)

    def test_encode_decode_roundtrip(self):
        """Verify bit packing roundtrip with non-zero group indexes."""
        test_cases = [
            (1, 1),
            (1, 500),
            (2, 100000),
            (10, 0),
            (100, 123456789),
            (0x7FFFFFFF, 0xFFFFFFFF),  # Max 31-bit group index & max 32-bit msg id
        ]
        for group_idx, raw_id in test_cases:
            global_id = encode_global_msg_id(group_idx, raw_id)
            expected_global_id = (group_idx << 32) | (raw_id & 0xFFFFFFFF)
            assert global_id == expected_global_id

            decoded_group, decoded_raw = decode_global_msg_id(global_id)
            assert decoded_group == group_idx
            assert decoded_raw == raw_id

    def test_encode_negative_group_index_raises_value_error(self):
        """Verify negative group_index raises ValueError."""
        with pytest.raises(ValueError):
            encode_global_msg_id(-1, 100)

    def test_encode_negative_raw_msg_id_raises_value_error(self):
        """Verify negative raw_msg_id raises ValueError."""
        with pytest.raises(ValueError, match="raw_msg_id must be a non-negative integer"):
            encode_global_msg_id(1, -10)

    def test_encode_both_negative_raises_value_error(self):
        """Verify negative group_index and raw_msg_id raise ValueError."""
        with pytest.raises(ValueError):
            encode_global_msg_id(-5, -5)

    def test_decode_negative_global_id_raises_value_error(self):
        """Verify negative global_id raises ValueError."""
        with pytest.raises(ValueError):
            decode_global_msg_id(-100)

    def test_invalid_types_raise_type_error(self):
        """Verify non-integer types raise TypeError."""
        with pytest.raises(TypeError):
            encode_global_msg_id("1", 100)  # String group_index
        with pytest.raises(TypeError):
            encode_global_msg_id(1, "100")  # String raw_msg_id
        with pytest.raises(TypeError):
            encode_global_msg_id(True, 100)  # Bool group_index
        with pytest.raises(TypeError):
            decode_global_msg_id("100")  # String global_id
        with pytest.raises(TypeError):
            decode_global_msg_id(False)  # Bool global_id
