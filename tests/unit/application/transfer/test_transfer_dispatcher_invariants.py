"""Unit tests covering Stage B1 invariants: resume byte accuracy, dispatcher deduplication, and service facade."""

import asyncio
import hashlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from core_app.application.transfer.dispatcher import TransferDispatcher
from core_app.application.transfer.transfer_service import TransferService
from core_app.core.utils import encode_global_msg_id
from core_app.infrastructure.local_fs import file_processor as fp
from core_app.presentation.web_bridge.app_service import TDriveService


def _make_worker_bot(worker_id: int, name: str) -> MagicMock:
    bot = MagicMock()
    bot.is_connected.return_value = True
    bot.tdrive_worker_id = worker_id
    bot.tdrive_worker_name = name
    return bot


def _make_download_state(bots, main_client):
    return SimpleNamespace(
        clients_pool=bots,
        client=main_client,
        bot_cooldown_until={},
        get_telegram_group_id=lambda _g_idx: 10001,
    )


class TestCompletedPartsBytes:
    def test_exact_final_partial_chunk_size(self):
        chunk = fp.CHUNK_SIZE  # 8 MB
        total = chunk + 2 * 1024 * 1024  # 10 MB total => part 1 = 8 MB, part 2 = 2 MB
        assert fp.compute_completed_parts_bytes([2], total) == 2 * 1024 * 1024
        assert fp.compute_completed_parts_bytes([1], total) == chunk
        assert fp.compute_completed_parts_bytes([1, 2], total) == total
        assert fp.compute_completed_parts_bytes([[1, 10, "h1"], [2, 11, "h2"]], total) == total
        assert fp.compute_completed_parts_bytes([{"part_num": 2}, {"part_num": 2}], total) == 2 * 1024 * 1024

    def test_exact_multiple_and_edge_cases(self):
        chunk = fp.CHUNK_SIZE
        assert fp.compute_completed_parts_bytes([2], 2 * chunk) == chunk
        assert fp.compute_completed_parts_bytes([1, 2], 2 * chunk) == 2 * chunk
        assert fp.compute_completed_parts_bytes([1], 0) == 0
        assert fp.compute_completed_parts_bytes([], 100) == 0
        assert fp.compute_completed_parts_bytes([0, -1, 99, "bad"], 2 * chunk) == 0
        assert fp.compute_completed_parts_bytes([1, 3], None) == 2 * chunk

    def test_transfer_service_initial_resume_progress_uses_exact_partial_chunk(self):
        chunk = fp.CHUNK_SIZE
        total = chunk + 1234
        info = {
            "is_folder": False,
            "status": "paused",
            "total_size": total,
            "transferred_parts": [2],
        }
        assert TransferService._compute_initial_resume_progress(info) == 1234


class TestDispatcherSharedLoop:
    @pytest.mark.asyncio
    async def test_dispatch_upload_and_stream_produce_equivalent_results(self, tmp_path, monkeypatch):
        sample = tmp_path / "sample.bin"
        payload = b"hello-tdrive-" * 500
        sample.write_bytes(payload)
        file_hash = hashlib.sha256(payload).hexdigest()

        uploaded_calls = []

        async def fake_upload_chunk(_ss, _gid, part_num, part_bytes, _progress_cb):
            uploaded_calls.append((part_num, len(part_bytes)))
            return 100 + part_num

        monkeypatch.setattr(TransferDispatcher, "_upload_chunk_with_failover", fake_upload_chunk)
        shared_state = SimpleNamespace(clients_pool=[])
        file_progress = []
        stream_progress = []

        res_file = await TransferDispatcher.dispatch_upload(
            shared_state=shared_state,
            group_id=-1001,
            file_path=str(sample),
            original_file_hash=file_hash,
            progress_callback=lambda cur, tot: file_progress.append((cur, tot)),
        )

        async def chunk_iter():
            yield payload

        res_stream = await TransferDispatcher.dispatch_upload_stream(
            shared_state=shared_state,
            group_id=-1001,
            async_chunk_iter=chunk_iter(),
            original_file_hash=file_hash,
            total_size=len(payload),
            progress_callback=lambda cur, tot: stream_progress.append((cur, tot)),
        )

        assert len(res_file) == 1 and len(res_stream) == 1
        assert res_file[0][0] == res_stream[0][0] == 1
        assert res_file[0][1] == res_stream[0][1] == 101
        assert len(res_file[0][2]) == 64 and len(res_stream[0][2]) == 64
        assert uploaded_calls[0][0] == uploaded_calls[1][0] == 1
        assert uploaded_calls[0][1] == uploaded_calls[1][1]

    @pytest.mark.asyncio
    async def test_dispatch_upload_stream_closes_iterator_on_cancel(self, monkeypatch):
        closed = False

        async def cancellable_iter():
            nonlocal closed
            try:
                yield b"chunk-1"
                await asyncio.sleep(10)
            finally:
                closed = True

        async def slow_upload(*_args, **_kwargs):
            await asyncio.sleep(10)
            return 1

        monkeypatch.setattr(TransferDispatcher, "_upload_chunk_with_failover", slow_upload)
        shared_state = SimpleNamespace(clients_pool=[])
        task = asyncio.create_task(
            TransferDispatcher.dispatch_upload_stream(
                shared_state=shared_state,
                group_id=-1001,
                async_chunk_iter=cancellable_iter(),
                original_file_hash="a" * 64,
                total_size=7,
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed is True


class TestTDriveServiceFacadeMethods:
    def test_runtime_setting_facade_delegates(self):
        svc = object.__new__(TDriveService)
        svc._transfer_service = MagicMock()
        svc._preview_cache = MagicMock()

        svc.apply_default_runtime_settings(
            preview_cache_limit_gb=5,
            max_concurrent_transfers=4,
            speed_limit_enabled=True,
            upload_speed_limit_mbps=2.5,
            download_speed_limit_mbps=6.0,
            prevent_sleep_during_transfer=False,
        )

        svc._preview_cache.set_max_cache_size_gb.assert_called_once_with(5)
        svc._transfer_service.set_concurrency_limit.assert_called_once_with(4)
        svc._transfer_service.apply_speed_limits.assert_called_once_with(
            enabled=True, upload_mbps=2.5, download_mbps=6.0
        )
        svc._transfer_service.set_prevent_sleep.assert_called_once_with(False)

    def test_attach_and_detach_bridge_callbacks_respect_ownership(self):
        svc = object.__new__(TDriveService)
        svc._shared_state = SimpleNamespace(connection_emitter=None)
        svc._transfer_service = MagicMock()
        svc._transfer_service.watcher = SimpleNamespace(_callback=None)
        svc._transfer_service._refresh_callback = None
        svc._share_service = MagicMock()
        svc._share_service._refresh_callback = None
        svc.audio_player = MagicMock()
        svc.audio_player._state_callback = None
        svc.ingest_service = MagicMock()
        svc.ingest_service._refresh_callback = None
        svc.ingest_service.ytdlp_manager = MagicMock()
        svc.vendor_manager = MagicMock()
        svc._create_progress_adapter = MagicMock(return_value="adapted_cb")

        file_cb = MagicMock()
        refresh_cb = MagicMock()
        audio_cb = MagicMock()
        transfer_cb = MagicMock()
        comp_cb = MagicMock()
        conn_cb = MagicMock()

        svc.attach_bridge_callbacks(
            file_status_cb=file_cb,
            folder_refresh_cb=refresh_cb,
            audio_state_cb=audio_cb,
            transfer_progress_cb=transfer_cb,
            component_progress_cb=comp_cb,
        )
        svc._transfer_service.set_file_status_callback.assert_called_once_with(file_cb)
        svc._transfer_service.set_refresh_callback.assert_called_once_with(refresh_cb)
        svc._share_service.set_refresh_callback.assert_called_once_with(refresh_cb)
        svc.audio_player.set_state_callback.assert_called_once_with(audio_cb)
        svc.ingest_service.set_progress_callback.assert_called_once_with("adapted_cb")
        svc.ingest_service.ytdlp_manager.add_progress_listener.assert_called_once_with(comp_cb)
        svc.vendor_manager.add_progress_listener.assert_called_once_with(comp_cb)

        # Simulate ownership and verify detach clears owned callbacks
        svc._shared_state.connection_emitter = conn_cb
        svc._transfer_service._refresh_callback = refresh_cb
        svc._transfer_service.watcher._callback = file_cb
        svc._share_service._refresh_callback = refresh_cb
        svc.audio_player._state_callback = audio_cb
        svc.ingest_service._refresh_callback = refresh_cb
        svc.detach_bridge_callbacks(
            connection_emitter=conn_cb,
            file_status_cb=file_cb,
            folder_refresh_cb=refresh_cb,
            audio_state_cb=audio_cb,
            component_progress_cb=comp_cb,
        )
        assert svc._shared_state.connection_emitter is None
        assert svc._transfer_service.watcher._callback is None
        svc._transfer_service.set_refresh_callback.assert_called_with(None)
        svc._share_service.set_refresh_callback.assert_called_with(None)
        svc.audio_player.set_state_callback.assert_called_with(None)
        svc.ingest_service.set_progress_callback.assert_called_with(None)
        svc.ingest_service.ytdlp_manager.remove_progress_listener.assert_called_once_with(comp_cb)
        svc.vendor_manager.remove_progress_listener.assert_called_once_with(comp_cb)


class TestPreferredDownloadClientRouting:
    """Tests for sender-aware worker bot routing in TransferDispatcher."""

    def test_bot_uploaded_chunk_routes_only_to_owner_and_main(self):
        bot1 = _make_worker_bot(7001, "bot1")
        bot2 = _make_worker_bot(7002, "bot2")
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        state = _make_download_state([bot1, bot2], main_client)
        msg = SimpleNamespace(sender_id=7001, sender=SimpleNamespace(bot=True))

        preferred = TransferDispatcher._resolve_preferred_download_clients(
            state, start_index=0, msg_obj=msg
        )

        assert preferred == [bot1, main_client]
        assert bot2 not in preferred

    def test_cooled_down_owner_swaps_main_before_owner(self):
        bot1 = _make_worker_bot(7001, "bot1")
        bot2 = _make_worker_bot(7002, "bot2")
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        state = _make_download_state([bot1, bot2], main_client)
        state.bot_cooldown_until[id(bot1)] = time.monotonic() + 120.0
        msg = SimpleNamespace(sender_id=7001, sender=SimpleNamespace(bot=True))

        preferred = TransferDispatcher._resolve_preferred_download_clients(
            state, start_index=0, msg_obj=msg
        )

        assert preferred == [main_client, bot1]
        assert bot2 not in preferred

    def test_offline_or_deleted_bot_sender_routes_directly_to_main(self):
        bot1 = _make_worker_bot(7001, "bot1")
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        state = _make_download_state([bot1], main_client)
        msg = SimpleNamespace(sender_id=99999, sender=SimpleNamespace(bot=True))

        preferred = TransferDispatcher._resolve_preferred_download_clients(
            state, start_index=0, msg_obj=msg
        )

        assert preferred == [main_client]

    def test_main_user_and_untagged_mock_messages_preserve_round_robin(self):
        bot1 = _make_worker_bot(7001, "bot1")
        bot2 = _make_worker_bot(7002, "bot2")
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        state = _make_download_state([bot1, bot2], main_client)

        human_msg = SimpleNamespace(sender_id=500, sender=SimpleNamespace(bot=False))
        untagged_msg = MagicMock()  # sender_id is a MagicMock, not a valid int

        assert TransferDispatcher._resolve_preferred_download_clients(
            state, start_index=0, msg_obj=human_msg
        ) == [bot1, bot2, main_client]
        assert TransferDispatcher._resolve_preferred_download_clients(
            state, start_index=0, msg_obj=untagged_msg
        ) == [bot1, bot2, main_client]

    def test_untagged_worker_bots_fall_back_to_standard_failover(self):
        bot1 = MagicMock()
        bot1.is_connected.return_value = True  # no positive int tdrive_worker_id
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        state = _make_download_state([bot1], main_client)
        msg = SimpleNamespace(sender_id=7001, sender=SimpleNamespace(bot=True))

        assert TransferDispatcher._resolve_preferred_download_clients(
            state, start_index=0, msg_obj=msg
        ) == [bot1, main_client]

    @pytest.mark.asyncio
    async def test_dispatch_download_prefetches_only_owner_bot_and_skips_offline_bot_chunks(
        self, tmp_path, monkeypatch
    ):
        bot1 = _make_worker_bot(7001, "bot1")
        bot2 = _make_worker_bot(7002, "bot2")
        main_client = MagicMock()
        main_client.is_connected.return_value = True
        main_client._self_id = 500
        state = _make_download_state([bot1, bot2], main_client)

        msg_owner = SimpleNamespace(
            id=101, sender_id=7001, sender=SimpleNamespace(bot=True)
        )
        msg_offline_bot = SimpleNamespace(
            id=102, sender_id=99999, sender=SimpleNamespace(bot=True)
        )
        chunks = [
            {
                "part_num": 1,
                "message_id": encode_global_msg_id(1, 101),
                "part_hash": "a" * 64,
            },
            {
                "part_num": 2,
                "message_id": encode_global_msg_id(1, 102),
                "part_hash": "b" * 64,
            },
        ]
        fetch_calls = []

        async def fake_fetch(client, grouped_ids, batch_size=100):
            snapshot = {gid: list(ids) for gid, ids in grouped_ids.items()}
            fetch_calls.append((client, snapshot))
            if client is main_client:
                return {(10001, 101): msg_owner, (10001, 102): msg_offline_bot}
            return {}

        download_mock = AsyncMock(return_value=None)
        monkeypatch.setattr(
            TransferDispatcher, "_fetch_download_messages_batched", fake_fetch
        )
        monkeypatch.setattr(
            TransferDispatcher, "_download_chunk_with_failover", download_mock
        )

        await TransferDispatcher.dispatch_download(
            shared_state=state,
            file_details={"chunks": chunks, "size": 2, "hash": "f" * 64},
            save_path=str(tmp_path / "downloaded.bin"),
            chunk_callback=MagicMock(),
        )

        assert fetch_calls[0] == (main_client, {10001: [101, 102]})
        worker_fetches = fetch_calls[1:]
        assert worker_fetches == [(bot1, {10001: [101]})]
        assert all(client is not bot2 for client, _ in worker_fetches)
        assert download_mock.await_count == 2
        assert (tmp_path / "downloaded.bin").exists()
