import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from core_app.core.shared_state import SharedState
from core_app.core import utils
from core_app.infrastructure.telegram.metadata_manager import MetadataManager


@pytest.mark.asyncio
async def test_handle_deletion_routes_messages_to_correct_target_groups():
    shared_state = SharedState()
    shared_state.group_id = -1001111111111
    shared_state.group_id_map = {1: -1001111111111, 2: -1002222222222, 3: -1003333333333}

    mock_db = MagicMock()
    metadata_mgr = MetadataManager(mock_db, shared_state)

    mock_client = AsyncMock()

    # Construct deletion results containing global message IDs across multiple groups
    map_id_g1 = utils.encode_global_msg_id(1, 1001)
    chunk1_g1 = utils.encode_global_msg_id(1, 1002)
    chunk2_g2 = utils.encode_global_msg_id(2, 2001)
    preview_g3 = utils.encode_global_msg_id(3, 3001)

    deletion_results = [{"orphan": True, "map_msg_id_to_delete": map_id_g1}]

    map_data = {"file_1": {"c": [[1, chunk1_g1, "h1"], [2, chunk2_g2, "h2"]], "m": {"p": preview_g3}}}

    with patch.object(metadata_mgr, "fetch_map_file", new_callable=AsyncMock) as mock_fetch_map:
        mock_fetch_map.return_value = map_data

        await metadata_mgr.handle_deletion(
            client=mock_client, group_id=-1001111111111, api_id=12345, deletion_results=deletion_results
        )

        # Collect delete_messages calls
        delete_calls = mock_client.delete_messages.call_args_list
        deleted_by_group = {}
        for call in delete_calls:
            tg_id, raw_ids = call.args[0], call.args[1]
            if tg_id not in deleted_by_group:
                deleted_by_group[tg_id] = set()
            deleted_by_group[tg_id].update(raw_ids)

        # Verify messages routed to group 1 (-1001111111111)
        assert -1001111111111 in deleted_by_group
        assert 1001 in deleted_by_group[-1001111111111]
        assert 1002 in deleted_by_group[-1001111111111]

        # Verify messages routed to group 2 (-1002222222222)
        assert -1002222222222 in deleted_by_group
        assert 2001 in deleted_by_group[-1002222222222]

        # Verify messages routed to group 3 (-1003333333333)
        assert -1003333333333 in deleted_by_group
        assert 3001 in deleted_by_group[-1003333333333]
