"""Unit tests for core_app.infrastructure.telegram.client_hub (Stage 1 Cases 1-11)."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon.errors import FloodWaitError

from core_app.application.transfer.rate_limiter import AsyncRateLimiter
from core_app.core import utils
from core_app.infrastructure.telegram.client_hub import (
    ClientCancelledError,
    ClientCancelToken,
    ClientPriority,
    ClientRequest,
    TelegramClientHub,
    ThrottleLane,
    is_client_connected,
)


def _make_bot(name: str, worker_id: int, *, messages: dict[int, object] | None = None):
    msg_store = messages if messages is not None else {}
    bot = SimpleNamespace()
    bot.tdrive_worker_name = name
    bot.tdrive_worker_id = worker_id
    bot.is_connected = lambda: True

    async def _get_messages(_peer, ids=None):
        if isinstance(ids, list):
            return [msg_store.get(i) for i in ids]
        return msg_store.get(ids)

    bot.get_messages = AsyncMock(side_effect=_get_messages)
    bot.download_media = AsyncMock(return_value=b"payload-bytes")
    bot.send_message = AsyncMock(return_value=SimpleNamespace(id=555, sender_id=worker_id))
    return bot


def _make_main(user_id: int = 9001, *, messages: dict[int, object] | None = None):
    msg_store = messages if messages is not None else {}
    main = SimpleNamespace()
    main._self_id = user_id
    main.is_connected = lambda: True

    async def _get_messages(_peer, ids=None):
        if isinstance(ids, list):
            return [msg_store.get(i) for i in ids]
        return msg_store.get(ids)

    main.get_messages = AsyncMock(side_effect=_get_messages)
    main.download_media = AsyncMock(return_value=b"main-payload")
    return main


def _make_hub(main=None, bots=(), *, main_data_slots: int = 2):
    hub = TelegramClientHub(
        main_data_slots=main_data_slots,
        main_control_reserve_slots=1,
        worker_slots_per_bot=4,
        group_id_resolver=lambda g_idx: -1003929145314 if g_idx == 1 else None,
    )
    if main is not None:
        hub.attach_main_client(main)
    if bots:
        hub.set_worker_bots(list(bots))
    return hub


def test_case1_request_from_dict_to_dict_and_validation():
    sparse = {
        "source": "health.manual_repair",
        "op": "download_bytes",
        "priority": "P1_INTERACTIVE_UI",
        "target": {"scope": "storage_group", "global_msg_id": 4295032095},
        "routing": {"policy": "owner_bot_or_main"},
    }
    req = ClientRequest.from_dict(sparse)
    assert req.priority == ClientPriority.P1_INTERACTIVE_UI
    assert req.target.global_msg_id == 4295032095
    assert req.payload.data is None
    dumped = req.to_dict()
    assert dumped["source"] == "health.manual_repair"
    assert dumped["op"] == "download_bytes"
    assert dumped["target"]["raw_msg_id"] is None

    with pytest.raises(ValueError, match="Unknown keys"):
        ClientRequest.from_dict({**sparse, "bogus_field": 1})

    with pytest.raises(ValueError, match="integer or None"):
        ClientRequest.from_dict({"source": "t", "op": "get_messages", "target": {"global_msg_id": True}})

    # AsyncMock is_connected returning coroutine must close coroutine safely and return False
    async_client = SimpleNamespace(is_connected=AsyncMock(return_value=True))
    assert is_client_connected(async_client) is False


def test_case2_owner_bot_or_main_routing():
    bot_a = _make_bot("bot_a", 101)
    bot_b = _make_bot("bot_b", 102)
    main = _make_main(9001)
    hub = _make_hub(main, [bot_a, bot_b])

    # Connected owning bot at default P3 -> [owner_bot] (waits without grabbing main)
    req_owned = ClientRequest.from_dict(
        {
            "source": "t",
            "op": "get_messages",
            "target": {"group_id": -1003929145314, "raw_msg_id": 10},
            "routing": {"policy": "owner_bot_or_main", "known_sender_id": 102},
        }
    )
    assert hub.resolve_candidates(req_owned, raw_msg_id=10, group_id=-1003929145314) == [bot_b]

    # Connected owning bot at P1 interactive -> [owner_bot, main]
    req_owned_p1 = ClientRequest.from_dict(
        {
            "source": "t",
            "op": "get_messages",
            "priority": "P1_INTERACTIVE_UI",
            "target": {"group_id": -1003929145314, "raw_msg_id": 10},
            "routing": {"policy": "owner_bot_or_main", "known_sender_id": 102},
        }
    )
    assert hub.resolve_candidates(req_owned_p1, raw_msg_id=10, group_id=-1003929145314) == [bot_b, main]

    # Offline/deleted bot -> [main] only
    req_offline = ClientRequest.from_dict(
        {
            "source": "t",
            "op": "get_messages",
            "target": {"group_id": -1003929145314, "raw_msg_id": 11},
            "routing": {
                "policy": "owner_bot_or_main",
                "known_sender_id": 999,
                "known_sender_is_bot": True,
            },
        }
    )
    assert hub.resolve_candidates(req_offline, raw_msg_id=11, group_id=-1003929145314) == [main]

    # Human upload -> [main] directly (no read round-robin)
    req_human = ClientRequest.from_dict(
        {
            "source": "t",
            "op": "get_messages",
            "target": {"group_id": -1003929145314, "raw_msg_id": 12},
            "routing": {"policy": "owner_bot_or_main", "known_sender_id": 9001},
        }
    )
    assert hub.resolve_candidates(req_human, raw_msg_id=12, group_id=-1003929145314) == [main]


@pytest.mark.asyncio
async def test_case3_bot_to_bot_message_empty_fallback_to_main(caplog):
    msg_64799 = SimpleNamespace(id=64799, sender_id=9001, media=object())
    bot_blind = _make_bot("blind_bot", 101, messages={})
    main = _make_main(9001, messages={64799: msg_64799})
    hub = _make_hub(main, [bot_blind])
    # Seed cached owner so blind_bot is tried first and triggers MessageNotVisibleError -> main fallback.
    hub.sender_cache.put(-1003929145314, 64799, 101, is_bot_sender=True)

    caplog.set_level(logging.WARNING)
    result = await hub.execute(
        {
            "source": "health.manual_repair",
            "op": "get_messages",
            "priority": "P1_INTERACTIVE_UI",
            "target": {"group_id": -1003929145314, "raw_msg_id": 64799},
            "routing": {"policy": "owner_bot_or_main", "allow_main_fallback": True},
            "observability": {"tag": "file_id=373"},
        }
    )
    assert result is msg_64799
    assert bot_blind.get_messages.await_count == 1
    assert main.get_messages.await_count == 1
    assert any("blind_bot" in r.message and "health.manual_repair" in r.message for r in caplog.records)
    # Verify bot slot was released after fallback
    assert hub.slot_pool.snapshot() == {}


@pytest.mark.asyncio
async def test_case4_directional_bandwidth_isolation():
    up = AsyncRateLimiter(10.0)
    down = AsyncRateLimiter(10.0)
    main = _make_main(9001, messages={1: SimpleNamespace(id=1, sender_id=9001)})
    hub = _make_hub(main)
    ctrl = hub.attach_rate_limiters(
        up, down, loop=asyncio.get_running_loop(), enabled=True, throttle_mbps=1.0, idle_seconds=0.5
    )
    try:
        # P1 download demand caps ONLY download_limiter
        rel_dl = ctrl.begin_demand(ThrottleLane.DOWNLOAD, "preview")
        assert down.temporary_cap_mbps == 1.0
        assert up.temporary_cap_mbps is None
        rel_dl()
        ctrl.reset()

        # P2 upload demand caps ONLY upload_limiter
        rel_ul = ctrl.begin_demand(ThrottleLane.UPLOAD, "priority_upload")
        assert up.temporary_cap_mbps == 1.0
        assert down.temporary_cap_mbps is None
        rel_ul()
        ctrl.reset()

        # P3-P5 hub requests do not trigger throttling
        await hub.execute(
            {
                "source": "health.l2_scan",
                "op": "get_messages",
                "priority": "P5_BACKGROUND_MAINTENANCE",
                "target": {"group_id": -1003929145314, "raw_msg_id": 1},
            }
        )
        assert down.temporary_cap_mbps is None
        assert up.temporary_cap_mbps is None
    finally:
        hub.shutdown()


@pytest.mark.asyncio
async def test_case5_priority_p0_reserve_slot_and_live_aging():
    main = _make_main(9001)
    hub = _make_hub(main)

    # Saturate both main_data_slots
    assert hub.slot_pool.try_acquire(id(main), is_main=True, is_p0=False) == "normal"
    assert hub.slot_pool.try_acquire(id(main), is_main=True, is_p0=False) == "normal"
    assert hub.slot_pool.try_acquire(id(main), is_main=True, is_p0=False) is None

    # P0 still acquires the reserved main control slot
    assert hub.slot_pool.try_acquire(id(main), is_main=True, is_p0=True) == "control"
    hub.slot_pool.release(id(main), "control")
    hub.slot_pool.release(id(main), "normal")
    hub.slot_pool.release(id(main), "normal")

    # Live aging promotes P5 up to P3 (never above P3)
    req_p5 = ClientRequest.from_dict(
        {
            "source": "health.bg",
            "op": "get_messages",
            "priority": "P5_BACKGROUND_MAINTENANCE",
            "target": {"group_id": -1003929145314, "raw_msg_id": 1},
            "reliability": {"aging_boost_sec": 10.0},
        }
    )
    entry = hub.scheduler.register(req_p5, candidate_getter=lambda: [main], is_main_fn=hub.is_main_client)
    now = time.monotonic()
    assert entry.effective_priority(now) == int(ClientPriority.P5_BACKGROUND_MAINTENANCE)
    assert entry.effective_priority(now + 25.0) == int(ClientPriority.P3_USER_TRANSFER)
    assert entry.effective_priority(now + 500.0) == int(ClientPriority.P3_USER_TRANSFER)
    hub.scheduler.mark_finished(req_p5.request_id)


@pytest.mark.asyncio
async def test_case6_cancellation_prewarm_group_and_stream_handle():
    up = AsyncRateLimiter(10.0)
    down = AsyncRateLimiter(10.0)
    started_42 = asyncio.Event()
    closed_42 = False

    class _FakeStream:
        async def __aiter__(self):
            started_42.set()
            yield b"chunk1"
            await asyncio.sleep(5.0)

        async def aclose(self):
            nonlocal closed_42
            closed_42 = True

    msg_42 = SimpleNamespace(id=42, sender_id=9001, media=object())
    msg_99 = SimpleNamespace(id=99, sender_id=9001, media=object())
    main = _make_main(9001, messages={42: msg_42, 99: msg_99})
    main.iter_download = lambda _media, **_kw: _FakeStream()
    hub = _make_hub(main)
    hub.attach_rate_limiters(up, down, loop=asyncio.get_running_loop(), enabled=True, throttle_mbps=1.0)
    try:
        # Pre-cancelled token rejects immediately with no RPC or throttle
        token = ClientCancelToken()
        token.cancel("already_done")
        with pytest.raises(ClientCancelledError):
            await hub.execute(
                {
                    "source": "preview.image",
                    "op": "get_messages",
                    "priority": "P1_INTERACTIVE_UI",
                    "target": {"group_id": -1003929145314, "raw_msg_id": 42},
                    "observability": {"cancel_token": token},
                }
            )
        assert main.get_messages.await_count == 0
        assert down.temporary_cap_mbps is None

        # Open prewarm stream for 42 + active request for 99
        handle_42 = await hub.open_stream(
            {
                "source": "stream.prewarm",
                "op": "open_stream",
                "priority": "P2_REALTIME_PREFETCH",
                "target": {"group_id": -1003929145314, "raw_msg_id": 42},
                "observability": {"cancel_group": "stream:prewarm:42"},
            }
        )
        cancelled_count = hub.cancel_group("stream:prewarm:42", reason="switched_video")
        await asyncio.sleep(0)
        assert cancelled_count == 1
        assert handle_42._closed is True

        # Active video 99 unaffected
        got_99 = await hub.execute(
            {
                "source": "stream.active",
                "op": "get_messages",
                "priority": "P1_INTERACTIVE_UI",
                "target": {"group_id": -1003929145314, "raw_msg_id": 99},
                "observability": {"cancel_group": "stream:active:99"},
            }
        )
        assert got_99 is msg_99
        assert closed_42 is True
    finally:
        hub.shutdown()


@pytest.mark.asyncio
async def test_case7_floodwait_marks_cooldown_and_switches_immediately():
    msg_10 = SimpleNamespace(id=10, sender_id=101)
    bot = _make_bot("bot_flood", 101)
    bot.get_messages = AsyncMock(side_effect=FloodWaitError(request=None, capture=30))
    main = _make_main(9001, messages={10: msg_10})
    hub = _make_hub(main, [bot])

    t0 = time.monotonic()
    res = await hub.execute(
        {
            "source": "transfer.download",
            "op": "get_messages",
            "priority": "P3_USER_TRANSFER",
            "target": {"group_id": -1003929145314, "raw_msg_id": 10},
            "routing": {"policy": "owner_bot_or_main", "known_sender_id": 101},
        }
    )
    elapsed = time.monotonic() - t0
    assert res is msg_10
    assert elapsed < 1.0  # Switched immediately without sleeping 30s
    assert hub.is_in_cooldown(bot) is True
    assert hub.slot_pool.snapshot() == {}


@pytest.mark.asyncio
async def test_case8_upload_write_through_sender_cache_and_metadata_manager():
    from core_app.infrastructure.telegram.metadata_manager import MetadataManager

    bot_a = _make_bot("bot_a", 101)
    bot_b = _make_bot("bot_b", 102)
    main = _make_main(9001)
    hub = _make_hub(main, [bot_a, bot_b])
    shared_state = SimpleNamespace(
        client=main,
        clients_pool=[bot_a],
        client_hub=hub,
        active_group_index=1,
        group_id_map={1: -1003929145314},
        get_telegram_group_id=lambda idx: -1003929145314 if idx == 1 else None,
        api_id=12345,
        preview_cache=None,
        loop=asyncio.get_running_loop(),
    )
    mm = MetadataManager(MagicMock(), shared_state)
    global_id = await mm.save_map_file(main, -1003929145314, 12345, {"1": {"c": []}})
    g_idx, raw_id = utils.decode_global_msg_id(global_id)
    assert g_idx == 1 and raw_id == 555

    # Cache hit confirms bot_a owns raw_id=555 with zero probe RPC (P3 waits on bot_a; P1 spills to main)
    assert hub.sender_cache.get(-1003929145314, 555) == (101, True)
    req = ClientRequest.from_dict(
        {
            "source": "metadata.fetch_map_file",
            "op": "get_messages",
            "target": {"group_id": -1003929145314, "raw_msg_id": 555},
            "routing": {"policy": "owner_bot_or_main"},
        }
    )
    assert hub.resolve_candidates(req, raw_msg_id=555, group_id=-1003929145314) == [bot_a]
    req_p1 = ClientRequest.from_dict(
        {
            "source": "metadata.fetch_map_file",
            "op": "get_messages",
            "priority": "P1_INTERACTIVE_UI",
            "target": {"group_id": -1003929145314, "raw_msg_id": 555},
            "routing": {"policy": "owner_bot_or_main"},
        }
    )
    assert hub.resolve_candidates(req_p1, raw_msg_id=555, group_id=-1003929145314) == [bot_a, main]


@pytest.mark.asyncio
async def test_case9_cross_thread_cancel_token_safety():
    main = _make_main(9001)
    started = asyncio.Event()

    async def _slow_get(_peer, ids=None):
        started.set()
        await asyncio.sleep(5.0)
        return [None]

    main.get_messages = AsyncMock(side_effect=_slow_get)
    hub = _make_hub(main)
    token = ClientCancelToken()

    task = asyncio.create_task(
        hub.execute(
            {
                "source": "stream.prewarm",
                "op": "get_messages",
                "priority": "P2_REALTIME_PREFETCH",
                "target": {"group_id": -1003929145314, "raw_msg_id": 77},
                "observability": {"cancel_token": token},
            }
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)

    def _cancel_from_worker():
        token.cancel("ui_thread_cancel")

    t = threading.Thread(target=_cancel_from_worker)
    t.start()
    t.join(timeout=2.0)

    with pytest.raises((asyncio.CancelledError, ClientCancelledError)):
        await asyncio.wait_for(task, timeout=2.0)
    assert hub.slot_pool.snapshot() == {}


@pytest.mark.asyncio
async def test_case10_reset_session_keeps_throttle_reusable():
    up = AsyncRateLimiter(10.0)
    down = AsyncRateLimiter(10.0)
    main = _make_main(9001, messages={1: SimpleNamespace(id=1, sender_id=9001)})
    hub = _make_hub(main)
    ctrl = hub.attach_rate_limiters(
        up, down, loop=asyncio.get_running_loop(), enabled=True, throttle_mbps=1.0, idle_seconds=0.5
    )
    try:
        rel = ctrl.begin_demand(ThrottleLane.DOWNLOAD, "first_session")
        assert ctrl.is_lane_throttled(ThrottleLane.DOWNLOAD) is True
        rel()

        # Logout reset clears state but MUST keep controller reusable
        hub.reset_session()
        assert ctrl.is_lane_throttled(ThrottleLane.DOWNLOAD) is False
        assert down.temporary_cap_mbps is None

        hub.attach_main_client(main)
        rel2 = ctrl.begin_demand(ThrottleLane.DOWNLOAD, "second_session")
        assert ctrl.is_lane_throttled(ThrottleLane.DOWNLOAD) is True
        assert down.temporary_cap_mbps == 1.0
        rel2()
    finally:
        hub.shutdown()


@pytest.mark.asyncio
async def test_case11_no_head_of_line_blocking_across_clients():
    msg_bot = SimpleNamespace(id=200, sender_id=101)
    bot = _make_bot("idle_bot", 101, messages={200: msg_bot})
    main = _make_main(9001)
    hub = _make_hub(main, [bot])

    # Saturate main_client completely (data + control slots)
    assert hub.slot_pool.try_acquire(id(main), is_main=True, is_p0=False) == "normal"
    assert hub.slot_pool.try_acquire(id(main), is_main=True, is_p0=False) == "normal"
    assert hub.slot_pool.try_acquire(id(main), is_main=True, is_p0=True) == "control"

    # Enqueue a request waiting on saturated main_client
    blocked_task = asyncio.create_task(
        hub.execute(
            {
                "source": "sync.snapshot",
                "op": "get_messages",
                "priority": "P0_CRITICAL_CONTROL",
                "target": {"group_id": -1003929145314, "raw_msg_id": 1},
                "routing": {"policy": "main_only"},
            }
        )
    )
    await asyncio.sleep(0.02)

    # Request for idle owner_bot must complete immediately without waiting for main_client
    res = await asyncio.wait_for(
        hub.execute(
            {
                "source": "preview.image",
                "op": "get_messages",
                "priority": "P1_INTERACTIVE_UI",
                "target": {"group_id": -1003929145314, "raw_msg_id": 200},
                "routing": {"policy": "owner_bot_or_main", "known_sender_id": 101},
            }
        ),
        timeout=1.0,
    )
    assert res is msg_bot

    # Clean up blocked task and slots
    blocked_task.cancel()
    with pytest.raises((asyncio.CancelledError, ClientCancelledError)):
        await blocked_task
    hub.slot_pool.release(id(main), "control")
    hub.slot_pool.release(id(main), "normal")
    hub.slot_pool.release(id(main), "normal")


@pytest.mark.asyncio
async def test_case12_health_maintenance_and_pack_gc_via_client_hub():
    """Stage 3: health inspection, pack GC, and stop() succeed via TelegramClientHub."""
    from core_app.application.health import pack_gc_executor
    from core_app.application.health.maintenance_service import HealthMaintenanceService
    from core_app.application.file_system.thumbnail import pack_codec
    from core_app.core import crypto_handler as cr

    raw_pack = pack_codec.encode_pack({10: b"RIFF\x00\x00\x00\x00WEBPfake"})
    pack_hash = "a" * 64
    key = cr.generate_key(pack_hash[:32], pack_hash[-32:])
    enc_pack = cr.encrypt(raw_pack.data if hasattr(raw_pack, "data") else raw_pack.payload, key)

    bot_blind = _make_bot("blind_worker", 101, messages={})
    pack_msg = SimpleNamespace(
        id=500,
        sender_id=102,
        download_media=AsyncMock(return_value=enc_pack),
    )
    main = _make_main(9001, messages={500: pack_msg})
    hub = _make_hub(main, [bot_blind])
    shared_state = SimpleNamespace(
        client=main,
        clients_pool=[bot_blind],
        client_hub=hub,
        api_id=12345,
        group_id=-1003929145314,
        group_id_map={1: -1003929145314},
        get_telegram_group_id=lambda idx: -1003929145314 if idx == 1 else None,
        metadata_manager=None,
    )

    svc = HealthMaintenanceService(
        shared_state=shared_state,
        main_db=MagicMock(),
        preview_cache=None,
        transfer_db=None,
        tg_history_cache=None,
        pack_publisher=None,
        metadata_manager=None,
        stream_buffer=None,
        video_player=None,
        client_hub=hub,
    )
    await svc.stop()

    # 2. _load_surviving_blobs_for_pack succeeds when blind_worker cannot see msg 500
    global_pack_id = utils.encode_global_msg_id(1, 500)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(pack_gc_executor, "_load_surviving_pack_file_ids", lambda _db, _pid: [10])
        mp.setattr(pack_gc_executor, "ensure_webp_thumbnail", lambda b: b)
        blobs, complete = await pack_gc_executor._load_surviving_blobs_for_pack(
            bot_blind,
            shared_state,
            MagicMock(),
            None,
            {"msg_id": global_pack_id, "pack_hash": pack_hash},
        )
    assert complete is True
    assert 10 in blobs
    # Unknown sender routes directly to Main_Account without probing unrelated bots.
    assert bot_blind.get_messages.await_count == 0
    assert main.get_messages.await_count == 1


@pytest.mark.asyncio
async def test_case13_preview_service_hub_routing_and_single_download_throttle():
    """Phase 3: PreviewService routes through client_hub with main fallback and DOWNLOAD-only throttle."""
    from core_app.application.file_system.preview_service import PreviewService
    from core_app.core import crypto_handler as cr

    file_hash = "b" * 64
    key = cr.generate_key(file_hash[:32], file_hash[-32:])
    enc_preview = cr.encrypt(b"preview-jpeg-bytes", key)

    bot_blind = _make_bot("blind_preview_bot", 101, messages={})
    preview_msg = SimpleNamespace(
        id=700,
        sender_id=102,
        download_media=AsyncMock(return_value=enc_preview),
    )
    main = _make_main(9001, messages={700: preview_msg})
    hub = _make_hub(main, [bot_blind])
    up = AsyncRateLimiter(10.0)
    down = AsyncRateLimiter(10.0)
    ctrl = hub.attach_rate_limiters(
        up, down, loop=asyncio.get_running_loop(), enabled=True, throttle_mbps=1.0, idle_seconds=0.5
    )

    shared_state = SimpleNamespace(
        client=main,
        clients_pool=[bot_blind],
        client_hub=hub,
        realtime_demand_controller=ctrl,
        get_telegram_group_id=lambda idx: -1003929145314 if idx == 1 else None,
        api_id=12345,
    )
    svc = PreviewService.__new__(PreviewService)
    svc.shared_state = shared_state
    svc._metadata_port = MagicMock()

    global_prev_id = utils.encode_global_msg_id(1, 700)
    info = {
        "content_id": 10,
        "preview_msg_id": global_prev_id,
        "preview_hash": file_hash,
        "forward_key": None,
        "size": 18,
        "file_hash": file_hash,
    }
    try:
        data = await svc._download_preview_payload(bot_blind, 10, info)
        assert data == b"preview-jpeg-bytes"
        # Unknown sender routes directly to Main_Account without probing unrelated bots.
        assert bot_blind.get_messages.await_count == 0
        assert main.get_messages.await_count == 1
        # DOWNLOAD throttle engaged once; UPLOAD untouched
        assert ctrl.is_lane_throttled(ThrottleLane.DOWNLOAD) is True
        assert up.temporary_cap_mbps is None
        assert down.temporary_cap_mbps == 1.0
        assert ctrl.active_count(ThrottleLane.DOWNLOAD) == 0
    finally:
        hub.shutdown()


@pytest.mark.asyncio
async def test_case14_forwarded_stream_reader_main_only_and_p5_no_throttle():
    """Phase 3: ForwardedStreamReader uses MAIN_ONLY and does not throttle when realtime_demand=False."""
    from core_app.application.preview.forwarded_stream_reader import ForwardedStreamReader

    bot = _make_bot("should_not_be_used", 101)

    class _Stream:
        async def __aiter__(self):
            yield b"0123456789"

        async def aclose(self):
            pass

    fwd_msg = SimpleNamespace(id=888, sender_id=9001, media=object())
    main = _make_main(9001, messages={888: fwd_msg})
    main.iter_download = lambda _media, **_kw: _Stream()
    hub = _make_hub(main, [bot])
    up = AsyncRateLimiter(10.0)
    down = AsyncRateLimiter(10.0)
    ctrl = hub.attach_rate_limiters(
        up, down, loop=asyncio.get_running_loop(), enabled=True, throttle_mbps=1.0, idle_seconds=0.5
    )
    shared_state = SimpleNamespace(client=main, clients_pool=[bot], client_hub=hub)
    port = MagicMock()
    port.get_forwarded_media_by_key.return_value = {"telegram_channel_id": -100111, "forward_msg_id": 888}
    buffer = SimpleNamespace(shared_state=shared_state, _get_metadata_port=lambda: port)
    reader = ForwardedStreamReader(buffer)

    try:
        out = await reader.read_forwarded("fk_1", 0, 5, 10, realtime_demand=False)
        assert out == b"01234"
        assert bot.get_messages.await_count == 0
        assert main.get_messages.await_count == 1
        assert ctrl.is_lane_throttled(ThrottleLane.DOWNLOAD) is False
        assert ctrl.is_lane_throttled(ThrottleLane.UPLOAD) is False
    finally:
        hub.shutdown()


@pytest.mark.asyncio
async def test_case15_share_relay_resolve_thumbnails_uses_client_hub():
    """Phase 3: ShareRelayMixin._resolve_file_thumbnails fetches TDTP pack via client_hub with fallback."""
    from core_app.application.share.relay_helpers import ShareRelayMixin
    from core_app.application.file_system.thumbnail import pack_codec
    from core_app.core import crypto_handler as cr

    pack_hash = "c" * 64
    key = cr.generate_key(pack_hash[:32], pack_hash[-32:])
    built = pack_codec.encode_pack({10: b"RIFF\x00\x00\x00\x00WEBPfake"})
    enc_pack = cr.encrypt(built.payload, key)

    bot_blind = _make_bot("blind_share_bot", 101, messages={})
    pack_msg = SimpleNamespace(id=900, sender_id=102, download_media=AsyncMock(return_value=enc_pack))
    main = _make_main(9001, messages={900: pack_msg})
    hub = _make_hub(main, [bot_blind])
    global_pack_id = utils.encode_global_msg_id(1, 900)

    class _FakeCursor:
        def __init__(self):
            self._rows = []

        def execute(self, sql, *_args):
            if "FROM files" in sql:
                self._rows = [{"id": 10, "thumb_pack_msg_id": global_pack_id}]
            else:
                self._rows = [{"msg_id": global_pack_id, "pack_hash": pack_hash}]

        def fetchall(self):
            return self._rows

    class _FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            pass

        def cursor(self):
            return _FakeCursor()

    saved: list[dict] = []
    thumb_mgr = SimpleNamespace(
        get_thumbnails=lambda _ids: {} if not saved else {"10": "b64thumb"},
        save_thumbnails=lambda entries: saved.append(entries),
        import_package_bytes=lambda _b: None,
    )
    mixin = ShareRelayMixin()
    mixin.shared_state = SimpleNamespace(
        client=main,
        clients_pool=[bot_blind],
        client_hub=hub,
        get_telegram_group_id=lambda idx: -1003929145314 if idx == 1 else None,
    )
    mixin.main_db = SimpleNamespace(locked_connection=lambda: _FakeConn())
    mixin.thumb_manager = thumb_mgr

    res = await mixin._resolve_file_thumbnails(
        bot_blind,
        {"h1": {"file_id": 10, "has_thumb": 1, "thumb_pack_msg_id": global_pack_id, "folder_id": 1}},
    )
    assert res == {"h1": "b64thumb"}
    # Unknown sender routes directly to Main_Account without probing unrelated bots.
    assert bot_blind.get_messages.await_count == 0
    assert main.get_messages.await_count == 1
    assert len(saved) == 1 and 10 in saved[0]


def test_case16_get_diagnostics_snapshot_structure():
    """Phase 4: get_diagnostics_snapshot returns zero-I/O state across clients, scheduler, cache, throttle."""
    bot = _make_bot("diag_bot", 101)
    main = _make_main(9001)
    hub = _make_hub(main, [bot])
    hub.record_uploaded_message(-1003929145314, 123, bot)
    _ = hub.sender_cache.get(-1003929145314, 123)
    _ = hub.sender_cache.get(-1003929145314, 999)

    snap = hub.get_diagnostics_snapshot()
    assert len(snap["clients"]) == 2
    assert any(c["is_main"] is True for c in snap["clients"])
    assert any(c["name"] == "diag_bot" and c["is_main"] is False for c in snap["clients"])
    assert "queues" in snap["scheduler"] and "slots" in snap["scheduler"]
    assert snap["sender_cache"]["hits"] == 1
    assert snap["sender_cache"]["misses"] == 1
    assert snap["throttle"] is None


@pytest.mark.asyncio
async def test_case17_stream_buffer_prewarm_cancel_isolated_from_active_read():
    """Follow-up Case 15: cancel_readaheads cancels stream:prewarm:{id} without killing stream:active:{id}."""
    from core_app.application.preview.buffer import StreamBuffer

    main = _make_main(9001)
    hub = _make_hub(main, [], main_data_slots=2)
    up = AsyncRateLimiter(10.0)
    down = AsyncRateLimiter(10.0)
    ctrl = hub.attach_rate_limiters(
        up, down, loop=asyncio.get_running_loop(), enabled=True, throttle_mbps=1.0, idle_seconds=0.5
    )

    prewarm_started = asyncio.Event()
    active_started = asyncio.Event()
    active_release = asyncio.Event()
    prewarm_cancelled = False

    class _FakePort:
        def set_chunk_retry_policy(self, _policy):
            return None

        def reset_chunk_retry_policy(self, _token):
            pass

        def supports_progressive_download(self):
            return False

        async def ensure_client_connected(self, _ss):
            return main

        async def download_data_as_bytes(self, _client, _gid, msg_ids, _hash):
            nonlocal prewarm_cancelled
            raw_id = msg_ids[0]
            if raw_id == 1001:
                prewarm_started.set()
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    prewarm_cancelled = True
                    raise
            active_started.set()
            await active_release.wait()
            return b"active-chunk-ok"

    shared_state = SimpleNamespace(
        client=main,
        clients_pool=[],
        client_hub=hub,
        api_id=123,
        bot_cooldown_until={},
        get_telegram_group_id=lambda idx: -1003929145314 if idx == 1 else None,
        metadata_manager=None,
    )
    buf = StreamBuffer(shared_state, cache_size_mb=1, preview_cache=None, metadata_port=_FakePort())
    buf.chunk_size = 100
    chunk_map = {1: utils.encode_global_msg_id(1, 1001), 2: utils.encode_global_msg_id(1, 1002)}
    buf._chunk_map_cache[42] = chunk_map

    try:
        prewarm_task = asyncio.create_task(
            buf.prewarm_stream(42, 200, "h42", file_name="video.mkv", category="video_chunk")
        )
        active_task = asyncio.create_task(
            buf.read(
                file_id=42,
                offset=100,
                length=15,
                file_size=200,
                file_hash="h42",
                readahead=False,
                realtime_demand=True,
            )
        )
        await asyncio.wait_for(asyncio.gather(prewarm_started.wait(), active_started.wait()), timeout=2.0)
        assert ctrl.active_count(ThrottleLane.DOWNLOAD) == 2

        buf.cancel_readaheads(42)
        await asyncio.sleep(0.05)
        assert prewarm_cancelled is True
        assert not active_task.done()
        assert ctrl.active_count(ThrottleLane.DOWNLOAD) == 1

        active_release.set()
        active_data = await asyncio.wait_for(active_task, timeout=2.0)
        assert active_data == b"active-chunk-ok"

        await asyncio.wait_for(prewarm_task, timeout=2.0)

        assert ctrl.active_count(ThrottleLane.DOWNLOAD) == 0
        assert up.temporary_cap_mbps is None
        assert hub.slot_pool.snapshot() == {}
    finally:
        hub.shutdown()


@pytest.mark.asyncio
async def test_case18_stream_buffer_background_read_p5_no_throttle():
    """Follow-up Case 16: StreamBuffer.read(realtime_demand=False) runs at P5 without throttling."""
    from core_app.application.preview.buffer import StreamBuffer

    main = _make_main(9001)
    hub = _make_hub(main, [], main_data_slots=2)
    up = AsyncRateLimiter(10.0)
    down = AsyncRateLimiter(10.0)
    hub.attach_rate_limiters(
        up, down, loop=asyncio.get_running_loop(), enabled=True, throttle_mbps=1.0, idle_seconds=0.5
    )

    recorded_calls: list[dict[str, object]] = []
    orig_acquire = hub.acquire_slot

    def _spy_acquire(client, **kwargs):
        recorded_calls.append(dict(kwargs))
        return orig_acquire(client, **kwargs)

    hub.acquire_slot = _spy_acquire  # type: ignore[method-assign]

    class _FakePort:
        def set_chunk_retry_policy(self, _policy):
            return None

        def reset_chunk_retry_policy(self, _token):
            pass

        def supports_progressive_download(self):
            return False

        async def ensure_client_connected(self, _ss):
            return main

        async def download_data_as_bytes(self, _client, _gid, _msg_ids, _hash):
            return b"bg123"

    shared_state = SimpleNamespace(
        client=main,
        clients_pool=[],
        client_hub=hub,
        api_id=123,
        bot_cooldown_until={},
        get_telegram_group_id=lambda idx: -1003929145314 if idx == 1 else None,
        metadata_manager=None,
    )
    buf = StreamBuffer(shared_state, cache_size_mb=1, preview_cache=None, metadata_port=_FakePort())
    buf.chunk_size = 100
    buf._chunk_map_cache[77] = {1: utils.encode_global_msg_id(1, 2001)}

    try:
        out = await buf.read(
            file_id=77,
            offset=0,
            length=5,
            file_size=5,
            file_hash="h77",
            readahead=False,
            realtime_demand=False,
        )
        assert out == b"bg123"
        assert len(recorded_calls) == 1
        call = recorded_calls[0]
        assert call["priority"] == ClientPriority.P5_BACKGROUND_MAINTENANCE
        assert call["cancel_group"] == "stream:bg:77"
        assert call["throttle_lane"] == ThrottleLane.NONE
        assert call["trigger_bg_throttle"] is False
        assert down.temporary_cap_mbps is None
        assert up.temporary_cap_mbps is None
    finally:
        hub.shutdown()


@pytest.mark.asyncio
async def test_case19_media_repair_priority_cancel_group_and_forward_key_via_hub(monkeypatch):
    """Follow-up Case 17: media_repair_executor routes forward_key via hub and propagates cancel_group."""
    from core_app.application.health import media_repair_executor
    from core_app.infrastructure.database import forward_db

    bot = _make_bot("should_not_read_fwd", 101)
    closed_flag = False
    prefix_payload = b"A" * 5000

    class _FakeStream:
        async def __aiter__(self):
            yield prefix_payload[:2048]
            yield prefix_payload[2048:]

        async def aclose(self):
            nonlocal closed_flag
            closed_flag = True

    fwd_msg = SimpleNamespace(
        id=321,
        sender_id=9001,
        media=object(),
        download_media=AsyncMock(return_value=b"full-fwd-bytes"),
    )
    main = _make_main(9001, messages={321: fwd_msg})
    main.iter_download = lambda _media, **_kw: _FakeStream()
    hub = _make_hub(main, [bot])

    class _FakeFwdRepo:
        def __init__(self, _db):
            pass

        def get_media_by_key(self, _key):
            return {"telegram_channel_id": -100555, "forward_msg_id": 321}

    monkeypatch.setattr(forward_db, "ForwardDatabaseConnection", lambda: object())
    monkeypatch.setattr(forward_db, "ForwardRepository", _FakeFwdRepo)

    shared_state = SimpleNamespace(
        client=main,
        clients_pool=[bot],
        client_hub=hub,
        api_id=123,
        get_telegram_group_id=lambda idx: -1003929145314 if idx == 1 else None,
        metadata_manager=None,
    )
    fwd_row = {
        "file_id": 88,
        "map_id": 188,
        "name": "photo.jpg",
        "size": 100,
        "hash": "f" * 64,
        "forward_key": "fwd_88",
    }

    try:
        prefix = await media_repair_executor._download_file_bytes_for_repair(
            bot,
            shared_state,
            None,
            fwd_row,
            max_bytes=4096,
            prefix_only=True,
            priority=ClientPriority.P1_INTERACTIVE_UI,
            cancel_group="health:manual:test",
        )
        assert prefix == prefix_payload[:4096]
        assert closed_flag is True
        assert bot.get_messages.await_count == 0
        assert main.get_messages.await_count == 1

        full = await media_repair_executor._download_file_bytes_for_repair(
            bot,
            shared_state,
            None,
            fwd_row,
            max_bytes=4096,
            prefix_only=False,
            priority=ClientPriority.P1_INTERACTIVE_UI,
            cancel_group="health:manual:test",
        )
        assert full == b"full-fwd-bytes"
        assert bot.get_messages.await_count == 0

        # Cancellation path: must raise ClientCancelledError and NOT call record_transient_failure.
        started = asyncio.Event()

        async def _hang_get_messages(_peer, ids=None, **_kw):
            started.set()
            await asyncio.sleep(10)
            return []

        main.get_messages = AsyncMock(side_effect=_hang_get_messages)
        state_store = MagicMock()
        state_store.is_item_skipped.return_value = False
        repair_task = asyncio.create_task(
            media_repair_executor.repair_missing_thumbnails_batch(
                main_db=None,
                preview_cache=None,
                pack_publisher=None,
                stream_buffer=None,
                video_player=None,
                shared_state=shared_state,
                clients=[main, bot],
                file_rows=[fwd_row],
                state_store=state_store,
                health_logger=None,
                priority=ClientPriority.P1_INTERACTIVE_UI,
                cancel_group="health:manual:test",
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        cancelled_count = hub.cancel_group("health:manual:test", reason="user_abort")
        assert cancelled_count >= 1
        with pytest.raises((asyncio.CancelledError, ClientCancelledError)):
            await asyncio.wait_for(repair_task, timeout=2.0)
        assert state_store.record_transient_failure.call_count == 0
    finally:
        hub.shutdown()


@pytest.mark.asyncio
async def test_case20_scheduler_per_entry_wake_and_cached_candidates():
    """Follow-up Case 18: releasing a slot wakes highest-priority waiter fast without polling candidate_getter."""
    main = _make_main(9001)
    hub = _make_hub(main, [], main_data_slots=1)

    holder_ready = asyncio.Event()
    release_holder = asyncio.Event()

    async def _holder():
        async with hub.acquire_slot(main, priority=ClientPriority.P3_USER_TRANSFER):
            holder_ready.set()
            await release_holder.wait()

    p4_calls = 0
    p1_calls = 0
    order: list[str] = []

    def _p4_candidates():
        nonlocal p4_calls
        p4_calls += 1
        return [main]

    def _p1_candidates():
        nonlocal p1_calls
        p1_calls += 1
        return [main]

    p4_req = ClientRequest.from_dict(
        {
            "source": "test.p4",
            "op": "get_messages",
            "priority": ClientPriority.P4_REACTIVE_MAINTENANCE,
            "target": {"scope": "storage_group", "group_id": -1003929145314, "raw_msg_id": 1},
        }
    )
    p1_req = ClientRequest.from_dict(
        {
            "source": "test.p1",
            "op": "get_messages",
            "priority": ClientPriority.P1_INTERACTIVE_UI,
            "target": {"scope": "storage_group", "group_id": -1003929145314, "raw_msg_id": 2},
        }
    )

    try:
        holder_task = asyncio.create_task(_holder())
        await asyncio.wait_for(holder_ready.wait(), timeout=1.0)

        p4_entry = hub.scheduler.register(p4_req, candidate_getter=_p4_candidates, is_main_fn=hub.is_main_client)
        p1_entry = hub.scheduler.register(p1_req, candidate_getter=_p1_candidates, is_main_fn=hub.is_main_client)

        async def _wait_and_hold(name: str, entry):
            client, slot_kind = await hub.scheduler.wait_for_entry_slot(entry)
            order.append(name)
            hub.slot_pool.release(id(client), slot_kind)
            hub.scheduler.mark_finished(entry.request.request_id)
            hub.scheduler.notify()

        t_p4 = asyncio.create_task(_wait_and_hold("p4", p4_entry))
        t_p1 = asyncio.create_task(_wait_and_hold("p1", p1_entry))

        # Wait longer than 2x the 50ms fallback poll interval; cached candidates must prevent repeated lookups.
        await asyncio.sleep(0.14)
        p4_calls_before_release = p4_calls
        p1_calls_before_release = p1_calls
        assert p4_calls_before_release <= 3
        assert p1_calls_before_release <= 3

        t0 = time.monotonic()
        release_holder.set()
        await asyncio.wait_for(asyncio.gather(holder_task, t_p1, t_p4), timeout=1.0)
        elapsed = time.monotonic() - t0

        assert order[0] == "p1"
        assert order[1] == "p4"
        assert elapsed < 0.045
    finally:
        hub.shutdown()


@pytest.mark.asyncio
async def test_case21_failover_requeue_wakes_immediately_and_blocks_lower_priority():
    """Failover re-wait must stay in its priority queue so notify() wakes it and P5 cannot jump ahead."""
    main_msg = SimpleNamespace(id=501, sender_id=101, text="ok")
    owner_bot = _make_bot("blind_owner", 101, messages={})
    main = _make_main(9001, messages={501: main_msg})
    hub = _make_hub(main, [owner_bot], main_data_slots=1)
    hub.record_uploaded_message(-1003929145314, 501, owner_bot)

    holder_ready = asyncio.Event()
    release_holder = asyncio.Event()
    order: list[str] = []

    async def _holder():
        async with hub.acquire_slot(main, priority=ClientPriority.P3_USER_TRANSFER):
            holder_ready.set()
            await release_holder.wait()

    owner_attempted = asyncio.Event()
    orig_owner_get = owner_bot.get_messages

    async def _owner_get(peer, ids=None):
        owner_attempted.set()
        return await orig_owner_get(peer, ids=ids)

    owner_bot.get_messages = AsyncMock(side_effect=_owner_get)

    orig_main_get = main.get_messages

    async def _main_get(peer, ids=None):
        if ids == [501]:
            order.append("p1")
        return await orig_main_get(peer, ids=ids)

    main.get_messages = AsyncMock(side_effect=_main_get)

    try:
        holder_task = asyncio.create_task(_holder())
        await asyncio.wait_for(holder_ready.wait(), timeout=1.0)

        p1_task = asyncio.create_task(
            hub.execute(
                {
                    "source": "test.failover_p1",
                    "priority": ClientPriority.P1_INTERACTIVE_UI,
                    "op": "get_messages",
                    "target": {"scope": "storage_group", "group_id": -1003929145314, "raw_msg_id": 501},
                    "routing": {"policy": "owner_bot_or_main", "allow_main_fallback": True},
                }
            )
        )
        await asyncio.wait_for(owner_attempted.wait(), timeout=1.0)
        # Allow P1 to release owner_bot slot and re-enter wait_for_entry_slot([main_client]).
        await asyncio.sleep(0.02)

        async def _p5_waiter():
            async with hub.acquire_slot(main, priority=ClientPriority.P5_BACKGROUND_MAINTENANCE):
                order.append("p5")

        p5_task = asyncio.create_task(_p5_waiter())
        await asyncio.sleep(0.02)

        t0 = time.monotonic()
        release_holder.set()
        res = await asyncio.wait_for(p1_task, timeout=1.0)
        elapsed = time.monotonic() - t0
        await asyncio.wait_for(asyncio.gather(holder_task, p5_task), timeout=1.0)

        assert res is main_msg
        assert order == ["p1", "p5"]
        assert elapsed < 0.045
    finally:
        hub.shutdown()


def test_case22_routing_places_healthy_main_ahead_of_cooled_bots():
    """Healthy main_client must rank ahead of cooled-down bots and not be dropped by max_attempts."""
    healthy_bot = _make_bot("healthy_bot", 101)
    cooled_bot_1 = _make_bot("cooled_bot_1", 102)
    cooled_bot_2 = _make_bot("cooled_bot_2", 103)
    main = _make_main(9001)
    hub = _make_hub(main, [healthy_bot, cooled_bot_1, cooled_bot_2])
    hub.mark_cooldown(cooled_bot_1, 60.0)
    hub.mark_cooldown(cooled_bot_2, 60.0)

    rr_req = ClientRequest.from_dict(
        {
            "source": "test.rr",
            "op": "get_messages",
            "target": {"scope": "storage_group", "group_id": -1003929145314, "raw_msg_id": 1},
            "routing": {"policy": "worker_round_robin_then_main", "max_attempts": 3},
        }
    )
    rr_candidates = hub.resolve_candidates(rr_req)
    assert rr_candidates[:2] == [healthy_bot, main]
    assert len(rr_candidates) == 3

    owner_req = ClientRequest.from_dict(
        {
            "source": "test.unknown_sender",
            "op": "get_messages",
            "target": {"scope": "storage_group", "group_id": -1003929145314, "raw_msg_id": 2},
            "routing": {"policy": "owner_bot_or_main", "allow_main_fallback": True, "max_attempts": 3},
        }
    )
    # Unknown sender routes straight to Main_Account (no blind bot round-robin).
    owner_candidates = hub.resolve_candidates(owner_req)
    assert owner_candidates == [main]

    # When all worker bots are cooling down, healthy main_client must be first.
    hub.mark_cooldown(healthy_bot, 60.0)
    all_cooled = hub.resolve_candidates(rr_req)
    assert all_cooled[0] is main


@pytest.mark.asyncio
async def test_case23_unknown_sender_with_five_bots_routes_directly_to_main():
    """With 5 healthy worker bots and max_attempts=3, unknown sender reads go straight to Main_Account."""
    bots = [_make_bot(f"bot_{i}", 200 + i, messages={}) for i in range(5)]
    msg = SimpleNamespace(id=65093, sender_id=204, sender=SimpleNamespace(bot=True))
    main = _make_main(9001, messages={65093: msg})
    hub = _make_hub(main, bots)

    result = await hub.execute(
        {
            "source": "metadata.fetch_map_file",
            "op": "get_messages",
            "priority": "P1_INTERACTIVE_UI",
            "target": {"scope": "storage_group", "group_id": -1003929145314, "raw_msg_id": 65093},
            "routing": {
                "policy": "owner_bot_or_main",
                "allow_main_fallback": True,
                "max_attempts": 3,
            },
        }
    )
    assert result is msg
    assert main.get_messages.await_count == 1
    for b in bots:
        assert b.get_messages.await_count == 0
    # Sender metadata must be backfilled into sender_cache for subsequent reads.
    assert hub.sender_cache.get(-1003929145314, 65093) == (204, True)


@pytest.mark.asyncio
async def test_case24_priority_gated_main_fallback_matrix():
    """Verify full P0-P5 routing and dynamic failover rules for known owner_bot."""
    from telethon.errors import FloodWaitError

    from core_app.infrastructure.telegram.client_hub import (
        ClientOp,
        ClientPriority,
        ClientReliability,
        ClientRouting,
        ClientTarget,
        RoutingPolicy,
    )

    owner = _make_bot("owner_bot", 101, messages={})
    other = _make_bot("other_bot", 102, messages={})
    main = _make_main(9001, messages={})
    hub = _make_hub(main, [owner, other])

    def _req(prio: ClientPriority) -> ClientRequest:
        return ClientRequest(
            source="test.matrix",
            op=ClientOp.GET_MESSAGES,
            priority=prio,
            target=ClientTarget(group_id=-1003929145314, raw_msg_id=50),
            routing=ClientRouting(
                policy=RoutingPolicy.OWNER_BOT_OR_MAIN,
                allow_main_fallback=True,
                known_sender_id=101,
            ),
            reliability=ClientReliability(retry_on_floodwait=False),
        )

    # Healthy owner_bot matrix
    for p in (
        ClientPriority.P0_CRITICAL_CONTROL,
        ClientPriority.P1_INTERACTIVE_UI,
        ClientPriority.P2_REALTIME_PREFETCH,
    ):
        assert hub.resolve_candidates(_req(p)) == [owner, main]
    for p in (
        ClientPriority.P3_USER_TRANSFER,
        ClientPriority.P4_REACTIVE_MAINTENANCE,
        ClientPriority.P5_BACKGROUND_MAINTENANCE,
    ):
        assert hub.resolve_candidates(_req(p)) == [owner]

    # Cooled-down owner_bot matrix
    hub.mark_cooldown(owner, 60.0)
    for p in (
        ClientPriority.P0_CRITICAL_CONTROL,
        ClientPriority.P1_INTERACTIVE_UI,
        ClientPriority.P2_REALTIME_PREFETCH,
        ClientPriority.P3_USER_TRANSFER,
    ):
        assert hub.resolve_candidates(_req(p)) == [main, owner]
    for p in (
        ClientPriority.P4_REACTIVE_MAINTENANCE,
        ClientPriority.P5_BACKGROUND_MAINTENANCE,
    ):
        assert hub.resolve_candidates(_req(p)) == [owner]

    # Clear cooldown and test dynamic FloodWait failover on P3 vs P5.
    hub._cooldown_until.clear()
    sentinel = SimpleNamespace(id=50, sender_id=101)
    owner.get_messages = AsyncMock(side_effect=FloodWaitError(request=None, capture=10))
    main.get_messages = AsyncMock(return_value=[sentinel])

    # P3 fails over to main on FloodWait.
    res_p3 = await hub.execute(_req(ClientPriority.P3_USER_TRANSFER))
    assert res_p3 is sentinel
    assert main.get_messages.await_count == 1
    assert other.get_messages.await_count == 0

    # P5 must NOT steal main on FloodWait.
    hub._cooldown_until.clear()
    main.get_messages.reset_mock()
    with pytest.raises(FloodWaitError):
        await hub.execute(_req(ClientPriority.P5_BACKGROUND_MAINTENANCE))
    assert main.get_messages.await_count == 0

    # P5 DOES fail over to main on MessageNotVisibleError (empty response).
    hub._cooldown_until.clear()
    owner.get_messages = AsyncMock(return_value=[None])
    res_p5_missing = await hub.execute(_req(ClientPriority.P5_BACKGROUND_MAINTENANCE))
    assert res_p5_missing is sentinel
    assert main.get_messages.await_count == 1


@pytest.mark.asyncio
async def test_case25_map_s_field_and_map_sender_id_zero_probe_after_cache_clear():
    """Upload writes Map 's' + files.map_sender_id; clearing caches still hits owner_bot directly."""
    from core_app.infrastructure.database.main_db.database import DatabaseConnection
    from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
    from core_app.infrastructure.telegram.metadata_manager import MetadataManager
    import itertools

    DatabaseConnection._instance = None
    db = DatabaseConnection(":memory:")
    try:
        file_repo = FileRepository(db)
        with db.locked_connection() as conn:
            root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()[0]
        fid, _ = file_repo.add_file(root_id, "persist.bin", file_hash="hp", size=100, modif_date_ts=1.0)

        sent_texts = {}

        async def _fake_send_message(_gid, text):
            sent_texts[555] = text
            return SimpleNamespace(id=555)

        bot_owner = _make_bot("bot_owner", 101)
        bot_owner.send_message = AsyncMock(side_effect=_fake_send_message)
        bot_other = _make_bot("bot_other", 102)
        main = _make_main(9001)
        hub = _make_hub(main, [bot_owner, bot_other])
        shared_state = SimpleNamespace(
            client=main,
            clients_pool=[bot_owner, bot_other],
            client_hub=hub,
            active_group_index=1,
            active_telegram_group_id=-1003929145314,
            current_group_msg_count=0,
            group_id_map={1: -1003929145314},
            get_telegram_group_id=lambda idx: -1003929145314 if idx == 1 else None,
            api_id=12345,
            preview_cache=None,
            loop=asyncio.get_running_loop(),
        )
        mm = MetadataManager(db, shared_state)
        MetadataManager._map_rr_counter = itertools.count()
        chunk_gmid = utils.encode_global_msg_id(1, 777)

        await mm.process_file_transfer(
            main,
            12345,
            root_id,
            fid,
            [[1, chunk_gmid, "ch_hash"]],
            metadata={"k": "v"},
            chunk_senders={chunk_gmid: 102},
        )
        saved_map_gmid, saved_map_sender_id = file_repo.get_file_map_info(fid)
        assert saved_map_gmid is not None
        assert saved_map_sender_id == 101

        # Simulate app restart: clear both in-memory map cache and hub sender_cache.
        mm._map_cache.clear()
        hub.sender_cache.clear()
        map_msg = SimpleNamespace(id=555, text=sent_texts[555], sender_id=101)
        bot_owner.get_messages = AsyncMock(return_value=[map_msg])
        main.get_messages = AsyncMock(return_value=[None])

        chunks = await mm.get_file_chunks(main, 12345, fid)
        assert chunks == [[1, chunk_gmid, "ch_hash"]]
        # Map fetch went directly to bot_owner using files.map_sender_id (zero main probes).
        assert bot_owner.get_messages.await_count == 1
        assert main.get_messages.await_count == 0
        # Chunk sender 's' was hydrated into client_hub.sender_cache.
        assert hub.sender_cache.get(-1003929145314, 777) == (102, True)
    finally:
        DatabaseConnection._instance = None


@pytest.mark.asyncio
async def test_case26_open_stream_cleanup_on_cancel_timeout_and_floodwait_cooldown():
    """open_stream releases scheduler/slot/throttle on cancel or timeout and marks FloodWait cooldown."""
    from telethon.errors import FloodWaitError

    owner = _make_bot("owner_stream_bot", 101)
    main = _make_main(9001)
    hub = _make_hub(main, [owner])
    up = AsyncRateLimiter(10.0)
    down = AsyncRateLimiter(10.0)
    ctrl = hub.attach_rate_limiters(
        up, down, loop=asyncio.get_running_loop(), enabled=True, throttle_mbps=1.0, idle_seconds=0.5
    )

    try:
        # 1. Timeout during wait_for_entry_slot cleans up scheduler and throttle refcount.
        orig_wait = hub.scheduler.wait_for_entry_slot
        hub.scheduler.wait_for_entry_slot = AsyncMock(side_effect=TimeoutError("queue full"))
        with pytest.raises(TimeoutError):
            await hub.open_stream(
                {
                    "source": "stream.timeout",
                    "op": "open_stream",
                    "priority": "P1_INTERACTIVE_UI",
                    "target": {"group_id": -1003929145314, "raw_msg_id": 10},
                    "routing": {"policy": "owner_bot_or_main", "known_sender_id": 101},
                }
            )
        assert ctrl.active_count(ThrottleLane.DOWNLOAD) == 0
        assert hub.slot_pool.snapshot() == {}
        assert sum(hub.scheduler.get_diagnostics_snapshot()["queues"].values()) == 0
        hub.scheduler.wait_for_entry_slot = orig_wait

        # 2. FloodWaitError during open_client_stream marks cooldown and fails over to main.
        sentinel_msg = SimpleNamespace(id=10, sender_id=101, media=object())
        owner.get_messages = AsyncMock(side_effect=FloodWaitError(request=None, capture=30))
        main.get_messages = AsyncMock(return_value=[sentinel_msg])

        async def _fake_iter(_media, **_kwargs):
            yield b"stream-data"

        main.iter_download = _fake_iter

        handle = await hub.open_stream(
            {
                "source": "stream.flood",
                "op": "open_stream",
                "priority": "P1_INTERACTIVE_UI",
                "target": {"group_id": -1003929145314, "raw_msg_id": 10},
                "routing": {"policy": "owner_bot_or_main", "known_sender_id": 101},
            }
        )
        assert hub.is_in_cooldown(owner) is True
        chunks = [chunk async for chunk in handle]
        assert chunks == [b"stream-data"]
        assert ctrl.active_count(ThrottleLane.DOWNLOAD) == 0
        assert hub.slot_pool.snapshot() == {}
    finally:
        hub.shutdown()


@pytest.mark.asyncio
async def test_case27_save_map_file_with_sender_uses_hub_and_fails_over_on_floodwait():
    """save_map_file_with_sender skips cooled bots, handles FloodWait via hub, and caches sender."""
    from telethon.errors import FloodWaitError

    from core_app.infrastructure.telegram.metadata_manager import MetadataManager

    bot_cooled = _make_bot("bot_cooled", 101)
    bot_cooled.send_message = AsyncMock(side_effect=FloodWaitError(request=None, capture=20))
    bot_ok = _make_bot("bot_ok", 102)
    bot_ok.send_message = AsyncMock(return_value=SimpleNamespace(id=888))
    main = _make_main(9001)
    hub = _make_hub(main, [bot_cooled, bot_ok])
    hub.mark_cooldown(bot_cooled, 60.0)

    shared_state = SimpleNamespace(
        client=main,
        clients_pool=[bot_cooled, bot_ok],
        client_hub=hub,
        active_group_index=1,
        group_id_map={1: -1003929145314},
        get_telegram_group_id=lambda idx: -1003929145314 if idx == 1 else None,
        api_id=12345,
        preview_cache=None,
        loop=asyncio.get_running_loop(),
    )
    mm = MetadataManager(MagicMock(), shared_state)
    gmid, sender_id = await mm.save_map_file_with_sender(main, -1003929145314, 12345, {"1": {"c": []}})
    assert utils.decode_global_msg_id(gmid) == (1, 888)
    assert sender_id == 102
    assert bot_cooled.send_message.await_count == 0
    assert bot_ok.send_message.await_count == 1
    assert hub.sender_cache.get(-1003929145314, 888) == (102, True)
