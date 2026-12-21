import pytest
import asyncio
from unittest.mock import AsyncMock, MagicMock
from core_app.core.utils import encode_global_msg_id, decode_global_msg_id
from core_app.infrastructure.telegram import telegram_comms
from core_app.core.shared_state import SharedState


def test_bit_packing_boundary_values():
    """Verify bit-packing math across required extreme boundary values (group_index >= 1)."""
    # Boundary 1: group_index = 1, raw_msg_id = 0
    encoded0 = encode_global_msg_id(1, 0)
    assert encoded0 == 4294967296
    g_idx0, r_id0 = decode_global_msg_id(encoded0)
    assert (g_idx0, r_id0) == (1, 0)

    # Boundary 2: group_index = 1, raw_msg_id = 0xFFFFFFFF (4,294,967,295)
    encoded1 = encode_global_msg_id(1, 0xFFFFFFFF)
    assert encoded1 == 8589934591
    g_idx1, r_id1 = decode_global_msg_id(encoded1)
    assert (g_idx1, r_id1) == (1, 0xFFFFFFFF)

    # Boundary 3: group_index = 1, raw_msg_id = 1
    encoded2 = encode_global_msg_id(1, 1)
    assert encoded2 == 4294967297
    g_idx2, r_id2 = decode_global_msg_id(encoded2)
    assert (g_idx2, r_id2) == (1, 1)

    # Boundary 4: group_index = 0x7FFFFFFF (2,147,483,647, max 31-bit integer), raw_msg_id = 0xFFFFFFFF
    encoded3 = encode_global_msg_id(0x7FFFFFFF, 0xFFFFFFFF)
    assert encoded3 == 9223372036854775807
    g_idx3, r_id3 = decode_global_msg_id(encoded3)
    assert (g_idx3, r_id3) == (0x7FFFFFFF, 0xFFFFFFFF)


def test_bit_packing_negative_inputs():
    """Test invalid inputs (group_index <= 0, raw_msg_id < 0, global_id <= 0) to ensure ValueError is raised."""
    with pytest.raises(ValueError):
        encode_global_msg_id(0, 100)

    with pytest.raises(ValueError):
        encode_global_msg_id(-1, 0)

    with pytest.raises(ValueError):
        encode_global_msg_id(1, -1)

    with pytest.raises(ValueError):
        encode_global_msg_id(-1, -1)

    with pytest.raises(ValueError):
        decode_global_msg_id(-1)

    with pytest.raises(ValueError):
        decode_global_msg_id(0)


def test_bit_packing_type_validation():
    """Test non-integer inputs (bool, float, string) raise TypeError."""
    with pytest.raises(TypeError):
        encode_global_msg_id(True, 100)
    with pytest.raises(TypeError):
        encode_global_msg_id(100, False)
    with pytest.raises(TypeError):
        encode_global_msg_id(1.0, 100)
    with pytest.raises(TypeError):
        decode_global_msg_id(True)
    with pytest.raises(TypeError):
        decode_global_msg_id("4294967297")


def test_bit_packing_overflow_truncation_vulnerability():
    """
    Challenge: raw_msg_id exceeding 32-bit uint limit (>= 4,294,967,296).
    Verifies that raw_msg_id > 0xFFFFFFFF raises ValueError instead of silent truncation.
    """
    with pytest.raises(ValueError, match="exceeds 32-bit limit"):
        encode_global_msg_id(1, 0x100000000)


@pytest.mark.asyncio
async def test_group_rotation_threshold_exact():
    """Verify group rotation trigger at exactly 995,000 threshold."""
    shared_state = SharedState()
    shared_state.current_group_msg_count = 994999
    shared_state.max_group_messages = 995000
    shared_state.group_id_map = {1: -1001234567890}
    shared_state.active_group_index = 1

    client = AsyncMock()

    # Case A: At 994,999 -> count < 995,000, no rotation
    shared_state.client = client
    res = await telegram_comms.check_and_rotate_group_if_needed(shared_state)
    assert res is None

    # Case B: At 995,000 -> count >= 995,000, triggers rotation
    shared_state.current_group_msg_count = 995000

    mock_dialog = MagicMock()
    mock_dialog.name = "TDrive"
    mock_dialog.id = -1001234567890
    client.get_dialogs = AsyncMock(return_value=[mock_dialog])

    mock_channel = MagicMock()
    mock_channel.id = 9876543210
    mock_result = MagicMock()
    mock_result.chats = [mock_channel]
    client.return_value = mock_result

    res = await telegram_comms.check_and_rotate_group_if_needed(shared_state)
    assert res is not None
    new_idx, new_id = res
    assert new_idx == 2
    assert shared_state.active_group_index == 2
    assert shared_state.current_group_msg_count == 0


@pytest.mark.asyncio
async def test_group_rotation_concurrency_race_condition():
    """
    Challenge: Concurrent/rapid message increments crossing the 995,000 threshold.
    Tests whether multiple tasks calling check_and_rotate_group_if_needed concurrently
    will trigger redundant, duplicate rotate_storage_group calls due to lack of mutex.
    """
    shared_state = SharedState()
    shared_state.current_group_msg_count = 994995
    shared_state.max_group_messages = 995000
    shared_state.group_id_map = {1: -1001234567890}
    shared_state.active_group_index = 1

    client = AsyncMock()
    mock_dialog = MagicMock()
    mock_dialog.name = "TDrive"
    mock_dialog.id = -1001234567890
    client.get_dialogs = AsyncMock(return_value=[mock_dialog])
    shared_state.client = client

    rotation_call_count = 0
    active_rotations = 0
    max_simultaneous_rotations = 0

    async def mock_rotate(s, db_connection=None):
        nonlocal rotation_call_count, active_rotations, max_simultaneous_rotations
        rotation_call_count += 1
        active_rotations += 1
        if active_rotations > max_simultaneous_rotations:
            max_simultaneous_rotations = active_rotations

        # Simulate Telegram API network latency during channel creation
        await asyncio.sleep(0.05)

        s.active_group_index += 1
        s.current_group_msg_count = 0
        active_rotations -= 1
        return (s.active_group_index, -1009999999999)

    original_rotate = telegram_comms.rotate_storage_group
    telegram_comms.rotate_storage_group = mock_rotate

    try:
        # Simulate 10 concurrent upload tasks crossing threshold
        async def worker():
            shared_state.current_group_msg_count += 1
            return await telegram_comms.check_and_rotate_group_if_needed(shared_state)

        results = await asyncio.gather(*[worker() for _ in range(10)])

        rotations_triggered = [r for r in results if r is not None]

        # Verified Remedy:
        # _rotation_lock and double-checked count verification ensure exactly ONE rotation occurs.
        assert rotation_call_count == 1, f"Expected exactly 1 rotation under lock, got {rotation_call_count}"
        assert max_simultaneous_rotations == 1, f"Expected no overlapping rotations, got {max_simultaneous_rotations}"
        assert len(rotations_triggered) == 1

    finally:
        telegram_comms.rotate_storage_group = original_rotate


@pytest.mark.asyncio
async def test_group_rotation_overshoot_batch():
    """Test group rotation trigger when count overshoots threshold in large increments."""
    shared_state = SharedState()
    shared_state.current_group_msg_count = 994980
    shared_state.max_group_messages = 995000
    shared_state.group_id_map = {1: -1001234567890}
    shared_state.active_group_index = 1

    client = AsyncMock()
    mock_dialog = MagicMock()
    mock_dialog.name = "TDrive"
    mock_dialog.id = -1001234567890
    client.get_dialogs = AsyncMock(return_value=[mock_dialog])
    shared_state.client = client

    # Upload strategy adding batch of 50 previews at once
    shared_state.current_group_msg_count += 50  # 995,030 >= 995,000
    res = await telegram_comms.check_and_rotate_group_if_needed(shared_state)
    assert res is not None
    assert shared_state.active_group_index == 2
    assert shared_state.current_group_msg_count == 0


@pytest.mark.asyncio
async def test_group_rotation_failure_handling():
    """Test behavior when group rotation raises an exception (e.g. Telegram network error)."""
    shared_state = SharedState()
    shared_state.current_group_msg_count = 995000
    shared_state.max_group_messages = 995000
    shared_state.active_group_index = 1

    client = AsyncMock()
    client.side_effect = Exception("Telegram Connection Failed")
    client.get_dialogs = AsyncMock(side_effect=Exception("Telegram Connection Failed"))
    shared_state.client = client

    with pytest.raises(Exception, match="Telegram Connection Failed"):
        await telegram_comms.check_and_rotate_group_if_needed(shared_state)

    # Observe state after failure: current_group_msg_count remains >= threshold, active_group_index unchanged
    assert shared_state.current_group_msg_count == 995000
    assert shared_state.active_group_index == 1
