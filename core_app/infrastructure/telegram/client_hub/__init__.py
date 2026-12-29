"""Public exports for the unified TelegramClientHub package."""

from core_app.infrastructure.telegram.client_hub.hub import (
    ClientHubError,
    StreamHandle,
    TelegramClientHub,
)
from core_app.infrastructure.telegram.client_hub.operations import (
    MessageNotVisibleError,
    get_client_label,
)
from core_app.infrastructure.telegram.client_hub.request import (
    ClientCancelledError,
    ClientCancelToken,
    ClientObservability,
    ClientOp,
    ClientPayload,
    ClientPriority,
    ClientReliability,
    ClientRequest,
    ClientRouting,
    ClientTarget,
    ClientTraffic,
    RequestScope,
    RoutingPolicy,
    ThrottleLane,
    is_client_connected,
)
from core_app.infrastructure.telegram.client_hub.scheduler import (
    ClientSlotPool,
    PriorityClientScheduler,
    ScheduledEntry,
)
from core_app.infrastructure.telegram.client_hub.sender_cache import (
    SenderMetadataCache,
    extract_msg_sender,
)
from core_app.infrastructure.telegram.client_hub.throttle import (
    DirectionalThrottleController,
    resolve_throttle_lane,
)

__all__ = [
    "ClientCancelToken",
    "ClientCancelledError",
    "ClientHubError",
    "ClientObservability",
    "ClientOp",
    "ClientPayload",
    "ClientPriority",
    "ClientReliability",
    "ClientRequest",
    "ClientRouting",
    "ClientSlotPool",
    "ClientTarget",
    "ClientTraffic",
    "DirectionalThrottleController",
    "MessageNotVisibleError",
    "PriorityClientScheduler",
    "RequestScope",
    "RoutingPolicy",
    "ScheduledEntry",
    "SenderMetadataCache",
    "StreamHandle",
    "TelegramClientHub",
    "ThrottleLane",
    "extract_msg_sender",
    "get_client_label",
    "is_client_connected",
    "resolve_throttle_lane",
]
