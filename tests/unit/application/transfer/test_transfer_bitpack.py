import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from core_app.core.shared_state import SharedState
from core_app.core import utils
from core_app.application.transfer.dispatcher import TransferDispatcher


@pytest.mark.asyncio
async def test_dispatch_upload_bitpacks_message_ids_and_increments_count(tmp_path):
    # Setup test file
    test_file = tmp_path / "test_upload.bin"
    test_file.write_bytes(b"A" * 1024)
    file_path = str(test_file)

    shared_state = SharedState()
    shared_state.group_id = -1001111111111
    shared_state.active_group_index = 2
    shared_state.group_id_map = {1: -1001111111111, 2: -1002222222222}
    shared_state.current_group_msg_count = 10

    mock_client = AsyncMock()
    mock_client.is_connected = MagicMock(return_value=True)
    shared_state.client = mock_client

    mock_msg = MagicMock()
    mock_msg.id = 500

    with (
        patch(
            "core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", new_callable=AsyncMock
        ) as mock_upload,
        patch(
            "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed", new_callable=AsyncMock
        ) as mock_check_rotate,
    ):
        mock_upload.return_value = mock_msg

        chunks = await TransferDispatcher.dispatch_upload(
            shared_state,
            group_id=-1001111111111,
            file_path=file_path,
            original_file_hash="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        )

        assert len(chunks) == 1
        part_num, global_msg_id, part_hash = chunks[0]

        # Verify bit-packed ID: group_index=2, raw_id=500 -> (2 << 32) | 500
        expected_global_id = utils.encode_global_msg_id(2, 500)
        assert global_msg_id == expected_global_id
        decoded_g_idx, decoded_raw_id = utils.decode_global_msg_id(global_msg_id)
        assert decoded_g_idx == 2
        assert decoded_raw_id == 500

        # Verify message count incremented
        assert shared_state.current_group_msg_count == 11
        # Verify check_and_rotate_group_if_needed was invoked
        mock_check_rotate.assert_called()


@pytest.mark.asyncio
async def test_dispatch_download_decodes_global_msg_ids_per_group():
    shared_state = SharedState()
    shared_state.group_id = -1001111111111
    shared_state.group_id_map = {1: -1001111111111, 2: -1002222222222}

    mock_client = AsyncMock()
    mock_client.is_connected = MagicMock(return_value=True)
    shared_state.client = mock_client

    # Chunks from two different storage groups
    global_id_1 = utils.encode_global_msg_id(1, 101)
    global_id_2 = utils.encode_global_msg_id(2, 202)

    file_details = {
        "name": "multi_group.bin",
        "size": 2048,
        "hash": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "chunks": [
            {"part_num": 1, "message_id": global_id_1, "part_hash": "hash_ok"},
            {"part_num": 2, "message_id": global_id_2, "part_hash": "hash_ok"},
        ],
    }

    mock_msg1 = MagicMock()
    mock_msg1.id = 101
    mock_msg2 = MagicMock()
    mock_msg2.id = 202

    async def mock_get_messages(target_gid, ids):
        if target_gid == -1001111111111:
            return [mock_msg1]
        elif target_gid == -1002222222222:
            return [mock_msg2]
        return []

    mock_client.get_messages.side_effect = mock_get_messages

    with (
        patch("core_app.infrastructure.local_fs.file_processor.prepare_download_file"),
        patch("core_app.infrastructure.local_fs.file_processor.decrypt_bytes_and_write"),
        patch(
            "core_app.infrastructure.telegram.telegram_comms.download_single_chunk", new_callable=AsyncMock
        ) as mock_dl_chunk,
        patch("core_app.core.crypto_handler.hash_bytes") as mock_hash,
    ):
        mock_dl_chunk.return_value = b"decrypted_chunk_data"
        mock_hash.return_value = "hash_ok"

        # Dispatch download should complete without error across target groups
        await TransferDispatcher.dispatch_download(shared_state, file_details=file_details, save_path="/tmp/output.bin")

        # Verify get_messages was called for both target group IDs
        calls = mock_client.get_messages.call_args_list
        target_gids = [call.args[0] for call in calls]
        assert -1001111111111 in target_gids
        assert -1002222222222 in target_gids


@pytest.mark.asyncio
async def test_dispatch_upload_round_robins_single_chunk_files_across_bots(tmp_path):
    shared_state = SharedState()
    shared_state.group_id = -1001111111111
    shared_state.active_group_index = 1
    shared_state.group_id_map = {1: -1001111111111}
    shared_state.current_group_msg_count = 0

    bots = []
    for name in ("bot_1", "bot_2", "bot_3"):
        b = AsyncMock()
        b.is_connected = MagicMock(return_value=True)
        b.tdrive_worker_name = name
        bots.append(b)
    shared_state.clients_pool = bots

    used_clients = []

    async def fake_upload_chunk(client, group_id, part_bytes, cb):
        used_clients.append(client)
        m = MagicMock()
        m.id = len(used_clients)
        return m

    with (
        patch("core_app.infrastructure.telegram.telegram_comms.upload_single_chunk", side_effect=fake_upload_chunk),
        patch(
            "core_app.infrastructure.telegram.telegram_comms.check_and_rotate_group_if_needed",
            AsyncMock(return_value=None),
        ),
    ):
        for i in range(3):
            f = tmp_path / f"small_{i}.txt"
            f.write_bytes(b"small file")
            await TransferDispatcher.dispatch_upload(
                shared_state,
                group_id=-1001111111111,
                file_path=str(f),
                original_file_hash=f"{i}" * 64,
            )

    assert len(used_clients) == 3
    assert set(used_clients) == set(bots)
