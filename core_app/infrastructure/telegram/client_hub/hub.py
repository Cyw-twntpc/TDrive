"""Centralized TelegramClientHub coordinating routing, slots, cooldowns, cancellation, and throttling."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import itertools
import logging
import threading
import time
from typing import Any, AsyncIterator, Callable, Mapping, Optional, Sequence, Union

from telethon.errors import FloodWaitError

from core_app.core import utils
from core_app.infrastructure.telegram.client_hub.operations import (
    MessageNotVisibleError,
    execute_client_op,
    get_client_label,
    open_client_stream,
)
from core_app.infrastructure.telegram.client_hub.request import (
    ClientCancelToken,
    ClientCancelledError,
    ClientOp,
    ClientPriority,
    ClientRequest,
    RoutingPolicy,
    ThrottleLane,
    is_client_connected,
)
from core_app.infrastructure.telegram.client_hub.scheduler import (
    ClientSlotPool,
    PriorityClientScheduler,
)
from core_app.infrastructure.telegram.client_hub.sender_cache import SenderMetadataCache
from core_app.infrastructure.telegram.client_hub.throttle import (
    DirectionalThrottleController,
    resolve_throttle_lane,
)

logger = logging.getLogger(__name__)


class ClientHubError(RuntimeError):
    """Raised when TelegramClientHub cannot satisfy a request due to client/config errors."""


class StreamHandle:
    """Managed async iterator wrapping an underlying Telethon stream, slot, and throttle release."""

    def __init__(
        self,
        stream: Any,
        *,
        on_close: Callable[[], None],
    ) -> None:
        self._stream = stream
        self._on_close = on_close
        self._closed = False

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._iterate()

    async def __aenter__(self) -> StreamHandle:
        return self

    async def __aexit__(self, _exc_type, _exc, _tb) -> None:
        await self.close()

    async def _iterate(self) -> AsyncIterator[bytes]:
        if self._stream is None:
            return
        try:
            async for chunk in self._stream:
                if self._closed:
                    break
                if chunk:
                    yield bytes(chunk)
        finally:
            await self.close()

    async def close(self) -> None:
        """Close the underlying stream idempotently and release slot + throttle refcount."""
        if self._closed:
            return
        self._closed = True
        stream = self._stream
        self._stream = None
        if stream is not None:
            close_fn = getattr(stream, "aclose", None) or getattr(stream, "close", None)
            if callable(close_fn):
                try:
                    res = close_fn()
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    pass
        self._on_close()


class TelegramClientHub:
    """Single coordinator for Telegram client lifecycle, sender-aware routing, slots, and throttling."""

    def __init__(
        self,
        *,
        main_data_slots: int = 2,
        main_control_reserve_slots: int = 1,
        worker_slots_per_bot: int = 4,
        sender_cache_size: int = 4096,
        group_id_resolver: Optional[Callable[[int], Optional[int]]] = None,
    ) -> None:
        self._lock = threading.Lock()
        self._main_client: Any = None
        self._main_user_id: Optional[int] = None
        self._worker_bots: list[Any] = []
        self._cooldown_until: dict[int, float] = {}
        self._rr_counter = itertools.count()
        self._group_id_resolver = group_id_resolver
        self.sender_cache = SenderMetadataCache(max_size=sender_cache_size)
        self.slot_pool = ClientSlotPool(
            main_data_slots=main_data_slots,
            main_control_reserve_slots=main_control_reserve_slots,
            worker_slots_per_bot=worker_slots_per_bot,
        )
        self.scheduler = PriorityClientScheduler(self.slot_pool)
        self.throttle: Optional[DirectionalThrottleController] = None

    # --- Control Plane ---

    def set_group_id_resolver(self, resolver: Optional[Callable[[int], Optional[int]]]) -> None:
        """Attach a callback resolving ``group_index -> telegram_group_id``."""
        self._group_id_resolver = resolver

    def bind_cooldown_store(self, cooldown_dict: dict[int, float]) -> None:
        """Share the same dict instance as ``SharedState.bot_cooldown_until`` to avoid drift."""
        with self._lock:
            self._cooldown_until = cooldown_dict

    def attach_main_client(self, client: Any, *, user_id: Optional[int] = None) -> None:
        """Register or replace the primary user TelegramClient."""
        with self._lock:
            self._main_client = client
            if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0:
                self._main_user_id = user_id
            else:
                self._main_user_id = self._extract_self_id(client)
        self.scheduler.notify()

    def set_worker_bots(self, bots: Sequence[Any]) -> None:
        """Replace the worker bot pool snapshot."""
        with self._lock:
            self._worker_bots = [b for b in (bots or ()) if b is not None]
        self.scheduler.notify()

    def register_worker_bot(self, bot: Any) -> None:
        """Add one worker bot client if not already registered."""
        if bot is None:
            return
        with self._lock:
            if all(existing is not bot for existing in self._worker_bots):
                self._worker_bots.append(bot)
        self.scheduler.notify()

    def remove_worker_bot(self, bot: Any) -> None:
        """Remove one worker bot client from the registry."""
        if bot is None:
            return
        with self._lock:
            self._worker_bots = [existing for existing in self._worker_bots if existing is not bot]
        self.scheduler.notify()

    def attach_rate_limiters(
        self,
        upload_limiter: Any,
        download_limiter: Any,
        *,
        loop: Optional[asyncio.AbstractEventLoop] = None,
        enabled: bool = True,
        throttle_mbps: float = 1.0,
        idle_seconds: float = 3.0,
    ) -> DirectionalThrottleController:
        """Wire upload/download rate limiters into a DirectionalThrottleController."""
        ctrl = DirectionalThrottleController(
            upload_limiter,
            download_limiter,
            loop=loop,
            enabled=enabled,
            throttle_mbps=throttle_mbps,
            idle_seconds=idle_seconds,
        )
        self.throttle = ctrl
        return ctrl

    def configure_throttle(
        self,
        *,
        enabled: Optional[bool] = None,
        throttle_mbps: Optional[float] = None,
        idle_seconds: Optional[float] = None,
        lane: Optional[ThrottleLane] = None,
    ) -> None:
        """Update directional throttle settings when a controller is attached."""
        if self.throttle is not None:
            self.throttle.configure(
                enabled=enabled,
                throttle_mbps=throttle_mbps,
                idle_seconds=idle_seconds,
                lane=lane,
            )

    def get_client_display_name(self, client: Any) -> str:
        return get_client_label(client)

    def is_main_client(self, client: Any) -> bool:
        with self._lock:
            return client is not None and client is self._main_client

    def mark_cooldown(self, client: Any, seconds: float) -> None:
        """Record a FloodWait cooldown timestamp for ``client``."""
        if client is None or seconds <= 0:
            return
        until = time.monotonic() + float(seconds)
        with self._lock:
            cid = id(client)
            if until > self._cooldown_until.get(cid, 0.0):
                self._cooldown_until[cid] = until

    def is_in_cooldown(self, client: Any) -> bool:
        """Return True if ``client`` is currently cooling down."""
        if client is None:
            return False
        with self._lock:
            until = self._cooldown_until.get(id(client), 0.0)
        return float(until) > time.monotonic()

    def _cooldown_remaining(self, client: Any) -> float:
        if client is None:
            return 0.0
        with self._lock:
            return max(0.0, float(self._cooldown_until.get(id(client), 0.0)) - time.monotonic())

    def reset_session(self) -> None:
        """Reusable logout reset: cancel work, clear caches/cooldowns, keep hub usable."""
        self.scheduler.cancel_all(reason="session_reset")
        self.sender_cache.clear()
        with self._lock:
            self._main_client = None
            self._main_user_id = None
            self._worker_bots.clear()
            self._cooldown_until.clear()
        if self.throttle is not None:
            self.throttle.reset()

    def shutdown(self) -> None:
        """Permanent teardown on application exit."""
        self.scheduler.cancel_all(reason="shutdown")
        if self.throttle is not None:
            self.throttle.shutdown()

    @staticmethod
    def _extract_self_id(client: Any) -> Optional[int]:
        val = getattr(client, "_self_id", None)
        if isinstance(val, int) and not isinstance(val, bool) and val > 0:
            return val
        return None

    def _resolve_target_coords(self, req: ClientRequest) -> tuple[Optional[int], Optional[int]]:
        target = req.target
        group_id = target.group_id
        raw_msg_id = target.raw_msg_id
        if target.global_msg_id is not None:
            g_idx, decoded_raw = utils.decode_global_msg_id(int(target.global_msg_id))
            raw_msg_id = raw_msg_id if raw_msg_id is not None else decoded_raw
            if group_id is None and self._group_id_resolver is not None:
                group_id = self._group_id_resolver(g_idx)
        elif group_id is None and target.group_index is not None and self._group_id_resolver is not None:
            group_id = self._group_id_resolver(int(target.group_index))
        return group_id, raw_msg_id

    # --- Routing ---

    def resolve_candidates(
        self,
        req: ClientRequest,
        *,
        msg_obj: Any = None,
        raw_msg_id: Optional[int] = None,
        group_id: Optional[int] = None,
    ) -> list[Any]:
        """Compute ordered candidate clients honoring policy, sender ownership, and cooldowns."""
        with self._lock:
            main_client = self._main_client
            main_user_id = self._main_user_id or self._extract_self_id(main_client)
            bots = list(self._worker_bots)
            cooldowns = dict(self._cooldown_until)

        excluded = set(req.routing.exclude_client_ids or ())
        main_usable = is_client_connected(main_client) and id(main_client) not in excluded
        active_bots = [
            bot for bot in bots if is_client_connected(bot) and id(bot) not in excluded
        ]
        max_attempts = max(1, int(req.routing.max_attempts))
        now = time.monotonic()

        def _healthy(client: Any) -> bool:
            return float(cooldowns.get(id(client), 0.0)) <= now

        if req.routing.policy == RoutingPolicy.MAIN_ONLY or not req.routing.allow_worker_bots:
            return [main_client] if main_usable else []

        if req.routing.policy == RoutingPolicy.WORKER_ROUND_ROBIN_THEN_MAIN:
            ordered = self._rotate_bots(active_bots, _healthy)
            if main_usable and main_client not in ordered:
                ordered.append(main_client)
            return ordered[:max_attempts]

        # OWNER_BOT_OR_MAIN: route bot-uploaded messages to owning bot -> main account.
        sender_id: Optional[int] = req.routing.known_sender_id
        is_bot_sender: bool = bool(req.routing.known_sender_is_bot)
        if sender_id is None and msg_obj is not None:
            from core_app.infrastructure.telegram.client_hub.sender_cache import extract_msg_sender

            sender_id, is_bot_sender = extract_msg_sender(msg_obj)
        if sender_id is None and group_id is not None and raw_msg_id is not None:
            cached = self.sender_cache.get(group_id, raw_msg_id)
            if cached is not None:
                sender_id, is_bot_sender = cached

        bot_by_id: dict[int, Any] = {}
        for b in active_bots:
            wid = getattr(b, "tdrive_worker_id", None)
            if isinstance(wid, int) and not isinstance(wid, bool) and wid > 0:
                bot_by_id[wid] = b

        if sender_id is not None and sender_id in bot_by_id:
            owner_bot = bot_by_id[sender_id]
            if _healthy(owner_bot) or not main_usable:
                result = [owner_bot]
                if main_usable and req.routing.allow_main_fallback and main_client is not owner_bot:
                    result.append(main_client)
                return result[:max_attempts]
            return [main_client, owner_bot][:max_attempts]

        if sender_id is not None and (
            is_bot_sender or (main_user_id is not None and sender_id != main_user_id)
        ):
            return [main_client] if main_usable else []

        ordered = self._rotate_bots(active_bots, _healthy)
        if main_usable and req.routing.allow_main_fallback and main_client not in ordered:
            ordered.append(main_client)
        return ordered[:max_attempts]

    def _rotate_bots(self, bots: list[Any], is_healthy: Callable[[Any], bool]) -> list[Any]:
        if not bots:
            return []
        offset = next(self._rr_counter) % len(bots)
        rotated = bots[offset:] + bots[:offset]
        healthy = [b for b in rotated if is_healthy(b)]
        cooled = [b for b in rotated if not is_healthy(b)]
        return healthy + cooled

    def _arm_throttle(self, req: ClientRequest) -> Callable[[], None]:
        if self.throttle is None:
            return lambda: None
        lane = resolve_throttle_lane(
            req.priority,
            req.op,
            req.traffic.rate_limit_lane,
            req.traffic.trigger_bg_throttle,
        )
        if lane is None:
            return lambda: None
        return self.throttle.begin_demand(
            lane,
            req.traffic.throttle_reason or req.source,
            cap_mbps=req.traffic.throttle_cap_mbps,
            idle_seconds=req.traffic.throttle_idle_sec,
        )

    def _normalize_request(self, request: Union[ClientRequest, Mapping[str, Any]]) -> ClientRequest:
        if isinstance(request, ClientRequest):
            request.validate()
            return request
        return ClientRequest.from_dict(request)

    # --- Low-level Slot Context Manager (for TransferDispatcher TD512 streaming) ---

    @asynccontextmanager
    async def acquire_slot(
        self,
        client: Any,
        *,
        priority: ClientPriority = ClientPriority.P3_USER_TRANSFER,
        cancel_token: Optional[ClientCancelToken] = None,
    ) -> AsyncIterator[str]:
        """Acquire a single per-client slot respecting P0 main-account reservation."""
        req = ClientRequest(
            source="hub.acquire_slot",
            op=ClientOp.GET_MESSAGES,
            priority=priority,
            target=ClientRequest.__dataclass_fields__["target"].default_factory(),  # type: ignore[misc]
            observability=ClientRequest.__dataclass_fields__["observability"].default_factory(),  # type: ignore[misc]
        )
        req.observability.cancel_token = cancel_token
        entry = self.scheduler.register(
            req,
            candidate_getter=lambda: [client],
            is_main_fn=self.is_main_client,
        )
        slot_kind: Optional[str] = None
        try:
            _, slot_kind = await self.scheduler.wait_for_entry_slot(entry, preferred_clients=[client])
            yield slot_kind
        finally:
            if slot_kind is not None:
                self.slot_pool.release(id(client), slot_kind)
            self.scheduler.mark_finished(entry.request.request_id)
            self.scheduler.notify()

    # --- Data Plane ---

    def record_uploaded_message(self, group_id: int, raw_msg_id: int, client: Any) -> None:
        """Write-through uploader sender metadata after upload so reads need zero probe RPC."""
        if client is None:
            return
        sender_id = getattr(client, "tdrive_worker_id", None)
        is_bot = sender_id is not None
        if not is_bot:
            sender_id = self._main_user_id or self._extract_self_id(client)
        self.sender_cache.put(group_id, raw_msg_id, sender_id, is_bot_sender=is_bot)

    async def execute(self, request: Union[ClientRequest, Mapping[str, Any]]) -> Any:
        """Execute a ClientRequest with priority scheduling, slot isolation, and main fallback."""
        req = self._normalize_request(request)
        token = req.observability.cancel_token
        if token is not None and token.is_cancelled():
            raise ClientCancelledError(token.reason or "cancelled")
        group_id, raw_msg_id = self._resolve_target_coords(req)
        release_throttle = self._arm_throttle(req)
        entry = None
        try:
            candidates = self.resolve_candidates(req, raw_msg_id=raw_msg_id, group_id=group_id)
            if not candidates:
                raise ConnectionError(f"No connected Telegram client available for {req.source}.")

            entry = self.scheduler.register(
                req,
                candidate_getter=lambda: self.resolve_candidates(
                    req, raw_msg_id=raw_msg_id, group_id=group_id
                ),
                is_main_fn=self.is_main_client,
            )
            entry.runner_task = asyncio.current_task()
            tried_ids: set[int] = set()
            last_exc: Optional[BaseException] = None
            saw_not_visible = False

            while True:
                remaining = [c for c in candidates if id(c) not in tried_ids and is_client_connected(c)]
                if not remaining:
                    if last_exc is not None:
                        raise last_exc
                    if saw_not_visible:
                        return {} if req.op in (ClientOp.DOWNLOAD_MAP, ClientOp.DOWNLOAD_MAP_BATCH, ClientOp.GET_MESSAGES_BATCH) else None
                    raise ConnectionError(f"All candidate clients failed for {req.source}.")

                client, slot_kind = await self.scheduler.wait_for_entry_slot(
                    entry,
                    preferred_clients=remaining,
                    timeout=req.reliability.queue_wait_timeout_sec,
                )
                tried_ids.add(id(client))
                is_main = self.is_main_client(client)
                try:
                    return await execute_client_op(
                        client,
                        req,
                        is_main=is_main,
                        group_id=group_id,
                        raw_msg_id=raw_msg_id,
                        sender_cache=self.sender_cache,
                    )
                except MessageNotVisibleError:
                    # Release bot slot in finally BEFORE acquiring main_client on the next loop iteration.
                    saw_not_visible = True
                    continue
                except FloodWaitError as exc:
                    self.mark_cooldown(client, exc.seconds + 1.0)
                    last_exc = exc
                    logger.warning(
                        "ClientHub FloodWait (%ss) client=%s source=%s op=%s",
                        exc.seconds,
                        get_client_label(client),
                        req.source,
                        req.op.value,
                    )
                    if len([c for c in candidates if id(c) not in tried_ids]) == 0 and req.reliability.retry_on_floodwait:
                        await asyncio.sleep(min(float(exc.seconds) + 1.0, req.reliability.max_floodwait_sleep_sec))
                        tried_ids.discard(id(client))
                        continue
                    continue
                except (asyncio.CancelledError, ClientCancelledError):
                    raise
                except Exception as exc:
                    last_exc = exc
                    if not [c for c in candidates if id(c) not in tried_ids]:
                        raise
                    continue
                finally:
                    # Always release slot BEFORE failover or exit.
                    self.slot_pool.release(id(client), slot_kind)
                    self.scheduler.notify()
        finally:
            if entry is not None:
                self.scheduler.mark_finished(entry.request.request_id)
            release_throttle()

    async def execute_batch(self, request: Union[ClientRequest, Mapping[str, Any]]) -> dict[Any, Any]:
        """Execute a batch read/write request and return its mapping result."""
        res = await self.execute(request)
        return res if isinstance(res, dict) else {}

    async def open_stream(self, request: Union[ClientRequest, Mapping[str, Any]]) -> StreamHandle:
        """Open a managed StreamHandle holding a single slot and directional throttle refcount."""
        req = self._normalize_request(request)
        token = req.observability.cancel_token
        if token is not None and token.is_cancelled():
            raise ClientCancelledError(token.reason or "cancelled")
        group_id, raw_msg_id = self._resolve_target_coords(req)
        release_throttle = self._arm_throttle(req)
        candidates = self.resolve_candidates(req, raw_msg_id=raw_msg_id, group_id=group_id)
        if not candidates:
            release_throttle()
            raise ConnectionError(f"No connected Telegram client available for stream {req.source}.")

        entry = self.scheduler.register(
            req,
            candidate_getter=lambda: candidates,
            is_main_fn=self.is_main_client,
        )
        entry.runner_task = asyncio.current_task()
        tried_ids: set[int] = set()
        last_exc: Optional[BaseException] = None

        while True:
            remaining = [c for c in candidates if id(c) not in tried_ids and is_client_connected(c)]
            if not remaining:
                self.scheduler.mark_finished(entry.request.request_id)
                release_throttle()
                if last_exc is not None:
                    raise last_exc
                return StreamHandle(None, on_close=lambda: None)

            client, slot_kind = await self.scheduler.wait_for_entry_slot(
                entry,
                preferred_clients=remaining,
                timeout=req.reliability.queue_wait_timeout_sec,
            )
            tried_ids.add(id(client))
            is_main = self.is_main_client(client)
            try:
                stream = await open_client_stream(
                    client,
                    req,
                    is_main=is_main,
                    group_id=group_id,
                    raw_msg_id=raw_msg_id,
                    sender_cache=self.sender_cache,
                )
            except MessageNotVisibleError:
                self.slot_pool.release(id(client), slot_kind)
                self.scheduler.notify()
                continue
            except (asyncio.CancelledError, ClientCancelledError):
                self.slot_pool.release(id(client), slot_kind)
                self.scheduler.mark_finished(entry.request.request_id)
                self.scheduler.notify()
                release_throttle()
                raise
            except Exception as exc:
                self.slot_pool.release(id(client), slot_kind)
                self.scheduler.notify()
                last_exc = exc
                continue

            if stream is None:
                self.slot_pool.release(id(client), slot_kind)
                self.scheduler.mark_finished(entry.request.request_id)
                self.scheduler.notify()
                release_throttle()
                return StreamHandle(None, on_close=lambda: None)

            cleaned = False

            def _cleanup(cid: int = id(client), sk: str = slot_kind, rid: str = entry.request.request_id) -> None:
                nonlocal cleaned
                if cleaned:
                    return
                cleaned = True
                self.slot_pool.release(cid, sk)
                self.scheduler.mark_finished(rid)
                self.scheduler.notify()
                release_throttle()

            handle = StreamHandle(stream, on_close=_cleanup)

            def _on_cancel(_h: StreamHandle = handle, _entry: Any = entry, _clean: Callable[[], None] = _cleanup) -> None:
                if _h._closed:
                    return
                _h._closed = True
                raw_stream = _h._stream
                _h._stream = None
                if raw_stream is not None:
                    close_fn = getattr(raw_stream, "aclose", None) or getattr(raw_stream, "close", None)
                    if callable(close_fn):
                        try:
                            res = close_fn()
                            if asyncio.iscoroutine(res):
                                _entry.loop.create_task(res)
                        except Exception:
                            pass
                _clean()

            entry._on_cancel_cleanup = _on_cancel
            # open_stream has returned; cancelling the group must close the handle, not cancel the caller task.
            entry.runner_task = None
            return handle

    async def prefetch_senders(
        self,
        group_id: int,
        raw_msg_ids: Sequence[int],
        *,
        priority: ClientPriority = ClientPriority.P2_REALTIME_PREFETCH,
        cancel_token: Optional[ClientCancelToken] = None,
        cancel_group: Optional[str] = None,
    ) -> dict[int, Any]:
        """Batch-probe sender metadata on main_client in <=100-ID slices and cache results."""
        clean_ids = [
            int(mid)
            for mid in raw_msg_ids
            if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0
        ]
        if not clean_ids:
            return {}
        fetched: dict[int, Any] = {}
        for i in range(0, len(clean_ids), 100):
            slice_ids = clean_ids[i : i + 100]
            req = {
                "source": "hub.prefetch_senders",
                "priority": priority,
                "op": ClientOp.GET_MESSAGES_BATCH,
                "target": {"scope": "storage_group", "group_id": int(group_id), "batch_targets": slice_ids},
                "routing": {"policy": RoutingPolicy.MAIN_ONLY, "allow_worker_bots": False},
                "traffic": {"trigger_bg_throttle": False},
                "observability": {"cancel_token": cancel_token, "cancel_group": cancel_group},
            }
            part = await self.execute_batch(req)
            fetched.update(part)
        return fetched

    def cancel(self, request_id: str, reason: str = "cancelled") -> bool:
        return self.scheduler.cancel(request_id, reason=reason)

    def cancel_group(self, cancel_group: str, reason: str = "cancelled") -> int:
        return self.scheduler.cancel_group(cancel_group, reason=reason)

    def cancel_group_prefix(self, prefix: str, reason: str = "cancelled") -> int:
        return self.scheduler.cancel_group_prefix(prefix, reason=reason)

    def get_diagnostics_snapshot(self) -> dict[str, Any]:
        """Return a zero-I/O diagnostic snapshot of queues, slots, cooldowns, cache, and throttle."""
        now = time.monotonic()
        with self._lock:
            clients_info = []
            all_clients = ([self._main_client] if self._main_client is not None else []) + list(self._worker_bots)
            for c in all_clients:
                clients_info.append(
                    {
                        "name": get_client_label(c),
                        "is_main": c is self._main_client,
                        "connected": is_client_connected(c),
                        "cooldown_remaining_sec": round(
                            max(0.0, float(self._cooldown_until.get(id(c), 0.0)) - now), 2
                        ),
                    }
                )
        return {
            "clients": clients_info,
            "scheduler": self.scheduler.get_diagnostics_snapshot(),
            "sender_cache": self.sender_cache.stats(),
            "throttle": self.throttle.get_diagnostics_snapshot() if self.throttle is not None else None,
        }
