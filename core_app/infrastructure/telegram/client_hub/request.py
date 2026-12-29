"""Typed request schema, enums, cancel token, and client usability helper for TelegramClientHub."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, fields
from enum import Enum, IntEnum
import inspect
import threading
import uuid
from typing import Any, Callable, Mapping, Optional, Sequence, TypeVar

_EnumT = TypeVar("_EnumT", bound=Enum)


class ClientCancelledError(asyncio.CancelledError):
    """Raised when a ClientRequest is cancelled via token, request_id, or cancel group."""


class ClientPriority(IntEnum):
    """Scheduling priority tiers (lower numeric value executes first)."""

    P0_CRITICAL_CONTROL = 0
    P1_INTERACTIVE_UI = 1
    P2_REALTIME_PREFETCH = 2
    P3_USER_TRANSFER = 3
    P4_REACTIVE_MAINTENANCE = 4
    P5_BACKGROUND_MAINTENANCE = 5


class RequestScope(str, Enum):
    """Target Telegram context governing default routing semantics."""

    STORAGE_GROUP = "storage_group"
    FORWARDED_CHANNEL = "forwarded_channel"
    RELAY_CHANNEL = "relay_channel"
    EXTERNAL_CHAT = "external_chat"


class RoutingPolicy(str, Enum):
    """Client selection policy applied by TelegramClientHub."""

    OWNER_BOT_OR_MAIN = "owner_bot_or_main"
    MAIN_ONLY = "main_only"
    WORKER_ROUND_ROBIN_THEN_MAIN = "worker_round_robin_then_main"


class ClientOp(str, Enum):
    """Enumerated Telegram operations supported by ClientHub."""

    GET_MESSAGES = "get_messages"
    GET_MESSAGES_BATCH = "get_messages_batch"
    DOWNLOAD_BYTES = "download_bytes"
    DOWNLOAD_MAP = "download_map"
    DOWNLOAD_MAP_BATCH = "download_map_batch"
    OPEN_STREAM = "open_stream"
    UPLOAD_BYTES = "upload_bytes"
    UPLOAD_CHUNK = "upload_chunk"
    SEND_TEXT = "send_text"
    FORWARD_BATCH = "forward_batch"
    DELETE_MESSAGES = "delete_messages"
    GET_GROUP_MSG_COUNT = "get_group_msg_count"
    JOIN_CHANNEL = "join_channel"


class ThrottleLane(str, Enum):
    """Independent directional background throttling lanes."""

    DOWNLOAD = "download"
    UPLOAD = "upload"
    NONE = "none"


def is_client_connected(client: Any) -> bool:
    """Return True when a Telegram client handle appears connected and usable.

    Handles test doubles lacking ``is_connected`` and safely closes unawaited
    coroutines returned by ``AsyncMock`` to prevent ``RuntimeWarning``.
    """
    if client is None:
        return False
    checker = getattr(client, "is_connected", None)
    if checker is None:
        return True
    if not callable(checker):
        return bool(checker)
    try:
        result = checker()
    except Exception:
        return False
    if inspect.iscoroutine(result):
        try:
            result.close()
        except Exception:
            pass
        return False
    return bool(result)


def _validate_positive_int(value: Any, name: str) -> int:
    """Validate that a Telegram ID or message ID is a positive int and not a bool."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer (got {value!r}).")
    return value


def _validate_optional_int(value: Any, name: str, *, allow_negative: bool = False) -> Optional[int]:
    """Validate an optional integer field, rejecting booleans."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer or None (got {value!r}).")
    if not allow_negative and value <= 0:
        raise ValueError(f"{name} must be a positive integer (got {value!r}).")
    return value


def _coerce_enum(enum_cls: type[_EnumT], value: Any, name: str) -> _EnumT:
    """Coerce a raw enum instance, string name, or enum value into ``enum_cls``."""
    if isinstance(value, enum_cls):
        return value
    try:
        if isinstance(value, str) and value in enum_cls.__members__:
            return enum_cls.__members__[value]
        return enum_cls(value)
    except (KeyError, ValueError) as exc:
        raise ValueError(f"Invalid {name}: {value!r}.") from exc


def _check_known_keys(data: Mapping[str, Any], cls: type, section_name: str) -> None:
    """Reject unknown dictionary keys to catch typos early."""
    if not isinstance(data, Mapping):
        raise ValueError(f"{section_name} must be a mapping (got {type(data).__name__}).")
    allowed = {f.name for f in fields(cls)}
    unknown = sorted(set(data.keys()) - allowed)
    if unknown:
        raise ValueError(f"Unknown keys in {section_name}: {unknown}.")


class ClientCancelToken:
    """Thread-safe idempotent cancellation token attachable to one or more ClientRequests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled = False
        self._reason = ""
        self._callbacks: list[Callable[[], None]] = []

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    def is_cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def add_callback(self, cb: Callable[[], None]) -> None:
        """Register a cancellation callback; runs immediately if already cancelled."""
        invoke_now = False
        with self._lock:
            if self._cancelled:
                invoke_now = True
            else:
                self._callbacks.append(cb)
        if invoke_now:
            cb()

    def cancel(self, reason: str = "cancelled") -> None:
        """Mark the token cancelled and notify all registered callbacks exactly once."""
        callbacks: list[Callable[[], None]]
        with self._lock:
            if self._cancelled:
                return
            self._cancelled = True
            self._reason = str(reason or "cancelled")
            callbacks = list(self._callbacks)
            self._callbacks.clear()
        for cb in callbacks:
            try:
                cb()
            except Exception:
                pass


@dataclass
class ClientTarget:
    """Target Telegram coordinates (unused fields stay None)."""

    scope: RequestScope = RequestScope.STORAGE_GROUP
    group_id: Optional[int] = None
    group_index: Optional[int] = None
    global_msg_id: Optional[int] = None
    raw_msg_id: Optional[int] = None
    peer_id: Optional[int] = None
    channel_id: Optional[int] = None
    invite_hash: Optional[str] = None
    batch_targets: Optional[Sequence[Any]] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClientTarget:
        _check_known_keys(data, cls, "target")
        return cls(
            scope=_coerce_enum(RequestScope, data.get("scope", RequestScope.STORAGE_GROUP), "target.scope"),
            group_id=_validate_optional_int(data.get("group_id"), "target.group_id", allow_negative=True),
            group_index=_validate_optional_int(data.get("group_index"), "target.group_index"),
            global_msg_id=_validate_optional_int(data.get("global_msg_id"), "target.global_msg_id"),
            raw_msg_id=_validate_optional_int(data.get("raw_msg_id"), "target.raw_msg_id"),
            peer_id=_validate_optional_int(data.get("peer_id"), "target.peer_id", allow_negative=True),
            channel_id=_validate_optional_int(data.get("channel_id"), "target.channel_id", allow_negative=True),
            invite_hash=data.get("invite_hash"),
            batch_targets=list(data["batch_targets"]) if data.get("batch_targets") is not None else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope.value,
            "group_id": self.group_id,
            "group_index": self.group_index,
            "global_msg_id": self.global_msg_id,
            "raw_msg_id": self.raw_msg_id,
            "peer_id": self.peer_id,
            "channel_id": self.channel_id,
            "invite_hash": self.invite_hash,
            "batch_targets": list(self.batch_targets) if self.batch_targets is not None else None,
        }


@dataclass
class ClientRouting:
    """Routing policy and sender hints controlling candidate client selection."""

    policy: RoutingPolicy = RoutingPolicy.OWNER_BOT_OR_MAIN
    known_sender_id: Optional[int] = None
    known_sender_is_bot: Optional[bool] = None
    allow_sender_probe: bool = True
    allow_main_fallback: bool = True
    allow_worker_bots: bool = True
    preferred_client_role: Optional[str] = None
    max_attempts: int = 3
    exclude_client_ids: Optional[Sequence[int]] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClientRouting:
        _check_known_keys(data, cls, "routing")
        return cls(
            policy=_coerce_enum(RoutingPolicy, data.get("policy", RoutingPolicy.OWNER_BOT_OR_MAIN), "routing.policy"),
            known_sender_id=_validate_optional_int(data.get("known_sender_id"), "routing.known_sender_id"),
            known_sender_is_bot=data.get("known_sender_is_bot"),
            allow_sender_probe=bool(data.get("allow_sender_probe", True)),
            allow_main_fallback=bool(data.get("allow_main_fallback", True)),
            allow_worker_bots=bool(data.get("allow_worker_bots", True)),
            preferred_client_role=data.get("preferred_client_role"),
            max_attempts=_validate_positive_int(data.get("max_attempts", 3), "routing.max_attempts"),
            exclude_client_ids=(
                list(data["exclude_client_ids"]) if data.get("exclude_client_ids") is not None else None
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy.value,
            "known_sender_id": self.known_sender_id,
            "known_sender_is_bot": self.known_sender_is_bot,
            "allow_sender_probe": self.allow_sender_probe,
            "allow_main_fallback": self.allow_main_fallback,
            "allow_worker_bots": self.allow_worker_bots,
            "preferred_client_role": self.preferred_client_role,
            "max_attempts": self.max_attempts,
            "exclude_client_ids": (
                list(self.exclude_client_ids) if self.exclude_client_ids is not None else None
            ),
        }


@dataclass
class ClientPayload:
    """Payload, crypto, and streaming parameters (unused fields stay None)."""

    data: Optional[bytes] = None
    filename: Optional[str] = None
    text: Optional[str] = None
    force_document: bool = True
    encrypt_mode: Optional[str] = None
    crypto_hash: Optional[str] = None
    expected_hash: Optional[str] = None
    thumb: Optional[Any] = None
    stream_offset: Optional[int] = None
    stream_limit: Optional[int] = None
    request_size: Optional[int] = None
    parallel_workers: int = 1
    max_bytes: Optional[int] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClientPayload:
        _check_known_keys(data, cls, "payload")
        return cls(
            data=data.get("data"),
            filename=data.get("filename"),
            text=data.get("text"),
            force_document=bool(data.get("force_document", True)),
            encrypt_mode=data.get("encrypt_mode"),
            crypto_hash=data.get("crypto_hash"),
            expected_hash=data.get("expected_hash"),
            thumb=data.get("thumb"),
            stream_offset=_validate_optional_int(data.get("stream_offset"), "payload.stream_offset", allow_negative=True),
            stream_limit=_validate_optional_int(data.get("stream_limit"), "payload.stream_limit"),
            request_size=_validate_optional_int(data.get("request_size"), "payload.request_size"),
            parallel_workers=_validate_positive_int(data.get("parallel_workers", 1), "payload.parallel_workers"),
            max_bytes=_validate_optional_int(data.get("max_bytes"), "payload.max_bytes"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "data": f"<{len(self.data)} bytes>" if self.data is not None else None,
            "filename": self.filename,
            "text": self.text,
            "force_document": self.force_document,
            "encrypt_mode": self.encrypt_mode,
            "crypto_hash": self.crypto_hash,
            "expected_hash": self.expected_hash,
            "thumb": self.thumb,
            "stream_offset": self.stream_offset,
            "stream_limit": self.stream_limit,
            "request_size": self.request_size,
            "parallel_workers": self.parallel_workers,
            "max_bytes": self.max_bytes,
        }


@dataclass
class ClientTraffic:
    """Rate-limit lane and directional background throttle controls."""

    rate_limit_lane: Optional[ThrottleLane] = None
    bypass_rate_limit: bool = False
    trigger_bg_throttle: Optional[bool] = None
    throttle_reason: Optional[str] = None
    throttle_cap_mbps: Optional[float] = None
    throttle_idle_sec: Optional[float] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClientTraffic:
        _check_known_keys(data, cls, "traffic")
        raw_lane = data.get("rate_limit_lane")
        lane = _coerce_enum(ThrottleLane, raw_lane, "traffic.rate_limit_lane") if raw_lane is not None else None
        raw_trigger = data.get("trigger_bg_throttle")
        return cls(
            rate_limit_lane=lane,
            bypass_rate_limit=bool(data.get("bypass_rate_limit", False)),
            trigger_bg_throttle=bool(raw_trigger) if raw_trigger is not None else None,
            throttle_reason=data.get("throttle_reason"),
            throttle_cap_mbps=data.get("throttle_cap_mbps"),
            throttle_idle_sec=data.get("throttle_idle_sec"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rate_limit_lane": self.rate_limit_lane.value if self.rate_limit_lane is not None else None,
            "bypass_rate_limit": self.bypass_rate_limit,
            "trigger_bg_throttle": self.trigger_bg_throttle,
            "throttle_reason": self.throttle_reason,
            "throttle_cap_mbps": self.throttle_cap_mbps,
            "throttle_idle_sec": self.throttle_idle_sec,
        }


@dataclass
class ClientReliability:
    """Timeout, FloodWait retry, missing-message, and anti-starvation aging settings."""

    timeout_sec: Optional[float] = 30.0
    queue_wait_timeout_sec: Optional[float] = None
    retry_on_floodwait: bool = True
    max_floodwait_sleep_sec: float = 60.0
    fail_fast_if_missing: bool = True
    aging_boost_sec: float = 15.0

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClientReliability:
        _check_known_keys(data, cls, "reliability")
        return cls(
            timeout_sec=data.get("timeout_sec", 30.0),
            queue_wait_timeout_sec=data.get("queue_wait_timeout_sec"),
            retry_on_floodwait=bool(data.get("retry_on_floodwait", True)),
            max_floodwait_sleep_sec=float(data.get("max_floodwait_sleep_sec", 60.0)),
            fail_fast_if_missing=bool(data.get("fail_fast_if_missing", True)),
            aging_boost_sec=float(data.get("aging_boost_sec", 15.0)),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "timeout_sec": self.timeout_sec,
            "queue_wait_timeout_sec": self.queue_wait_timeout_sec,
            "retry_on_floodwait": self.retry_on_floodwait,
            "max_floodwait_sleep_sec": self.max_floodwait_sleep_sec,
            "fail_fast_if_missing": self.fail_fast_if_missing,
            "aging_boost_sec": self.aging_boost_sec,
        }


@dataclass
class ClientObservability:
    """Diagnostic metadata, cancellation handles, and progress callbacks."""

    tag: Optional[str] = None
    file_id: Optional[int] = None
    map_id: Optional[int] = None
    cancel_group: Optional[str] = None
    cancel_token: Optional[ClientCancelToken] = None
    on_progress: Optional[Callable[[int, int], Any]] = None

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClientObservability:
        _check_known_keys(data, cls, "observability")
        token = data.get("cancel_token")
        if token is not None and not isinstance(token, ClientCancelToken):
            raise ValueError("observability.cancel_token must be a ClientCancelToken or None.")
        return cls(
            tag=data.get("tag"),
            file_id=_validate_optional_int(data.get("file_id"), "observability.file_id"),
            map_id=_validate_optional_int(data.get("map_id"), "observability.map_id"),
            cancel_group=data.get("cancel_group"),
            cancel_token=token,
            on_progress=data.get("on_progress"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tag": self.tag,
            "file_id": self.file_id,
            "map_id": self.map_id,
            "cancel_group": self.cancel_group,
            "cancelled": self.cancel_token.is_cancelled() if self.cancel_token is not None else False,
        }


_STORAGE_GROUP_READ_OPS = frozenset(
    {
        ClientOp.GET_MESSAGES,
        ClientOp.GET_MESSAGES_BATCH,
        ClientOp.DOWNLOAD_BYTES,
        ClientOp.DOWNLOAD_MAP,
        ClientOp.DOWNLOAD_MAP_BATCH,
        ClientOp.OPEN_STREAM,
    }
)


@dataclass
class ClientRequest:
    """Unified request form accepted by TelegramClientHub."""

    source: str
    op: ClientOp
    priority: ClientPriority = ClientPriority.P3_USER_TRANSFER
    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    target: ClientTarget = field(default_factory=ClientTarget)
    routing: ClientRouting = field(default_factory=ClientRouting)
    payload: ClientPayload = field(default_factory=ClientPayload)
    traffic: ClientTraffic = field(default_factory=ClientTraffic)
    reliability: ClientReliability = field(default_factory=ClientReliability)
    observability: ClientObservability = field(default_factory=ClientObservability)

    def validate(self) -> None:
        """Validate required fields for the configured operation and scope."""
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("ClientRequest.source must be a non-empty string.")
        if self.op in (ClientOp.UPLOAD_BYTES, ClientOp.UPLOAD_CHUNK) and self.payload.data is None:
            raise ValueError(f"Operation {self.op.value} requires payload.data.")
        if self.op in _STORAGE_GROUP_READ_OPS and self.target.scope == RequestScope.STORAGE_GROUP:
            has_global = self.target.global_msg_id is not None
            has_pair = self.target.group_index is not None and self.target.raw_msg_id is not None
            has_direct = self.target.group_id is not None and self.target.raw_msg_id is not None
            has_batch = bool(self.target.batch_targets)
            if not (has_global or has_pair or has_direct or has_batch):
                raise ValueError(
                    f"STORAGE_GROUP read op {self.op.value} requires global_msg_id, "
                    "(group_index/group_id, raw_msg_id), or batch_targets."
                )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ClientRequest:
        """Construct and validate a ClientRequest from a sparse dictionary or JSON object."""
        _check_known_keys(data, cls, "request")
        if "source" not in data:
            raise ValueError("ClientRequest requires 'source'.")
        if "op" not in data:
            raise ValueError("ClientRequest requires 'op'.")
        req = cls(
            source=str(data["source"]),
            op=_coerce_enum(ClientOp, data["op"], "op"),
            priority=_coerce_enum(
                ClientPriority, data.get("priority", ClientPriority.P3_USER_TRANSFER), "priority"
            ),
            request_id=str(data["request_id"]) if data.get("request_id") else uuid.uuid4().hex,
            target=ClientTarget.from_dict(data["target"]) if data.get("target") is not None else ClientTarget(),
            routing=ClientRouting.from_dict(data["routing"]) if data.get("routing") is not None else ClientRouting(),
            payload=ClientPayload.from_dict(data["payload"]) if data.get("payload") is not None else ClientPayload(),
            traffic=ClientTraffic.from_dict(data["traffic"]) if data.get("traffic") is not None else ClientTraffic(),
            reliability=(
                ClientReliability.from_dict(data["reliability"])
                if data.get("reliability") is not None
                else ClientReliability()
            ),
            observability=(
                ClientObservability.from_dict(data["observability"])
                if data.get("observability") is not None
                else ClientObservability()
            ),
        )
        req.validate()
        return req

    def to_dict(self) -> dict[str, Any]:
        """Serialize the request into a JSON-friendly dict (omitting live callbacks)."""
        return {
            "request_id": self.request_id,
            "source": self.source,
            "priority": self.priority.name,
            "op": self.op.value,
            "target": self.target.to_dict(),
            "routing": self.routing.to_dict(),
            "payload": self.payload.to_dict(),
            "traffic": self.traffic.to_dict(),
            "reliability": self.reliability.to_dict(),
            "observability": self.observability.to_dict(),
        }
