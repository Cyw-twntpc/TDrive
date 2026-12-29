"""Pure routing, sender-aware candidate ordering, and coordinate helpers for TelegramClientHub."""

from __future__ import annotations

import itertools
import time
from typing import Any, Callable, Optional, Sequence

from core_app.core import utils
from core_app.infrastructure.telegram.client_hub.request import (
    ClientRequest,
    RoutingPolicy,
    is_client_connected,
)
from core_app.infrastructure.telegram.client_hub.sender_cache import (
    SenderMetadataCache,
    extract_msg_sender,
)


def extract_self_id(client: Any) -> Optional[int]:
    """Return a positive integer Telegram user ID from ``client._self_id`` when available."""
    val = getattr(client, "_self_id", None)
    if isinstance(val, int) and not isinstance(val, bool) and val > 0:
        return val
    return None


def resolve_target_coords(
    req: ClientRequest,
    group_id_resolver: Optional[Callable[[int], Optional[int]]],
) -> tuple[Optional[int], Optional[int]]:
    """Resolve ``(group_id, raw_msg_id)`` from global/indexed/raw coordinates on ``req.target``."""
    target = req.target
    group_id = target.group_id
    raw_msg_id = target.raw_msg_id
    if target.global_msg_id is not None:
        g_idx, decoded_raw = utils.decode_global_msg_id(int(target.global_msg_id))
        raw_msg_id = raw_msg_id if raw_msg_id is not None else decoded_raw
        if group_id is None and group_id_resolver is not None:
            group_id = group_id_resolver(g_idx)
    elif group_id is None and target.group_index is not None and group_id_resolver is not None:
        group_id = group_id_resolver(int(target.group_index))
    return group_id, raw_msg_id


def rotate_bots(
    bots: list[Any],
    is_healthy: Callable[[Any], bool],
    rr_counter: itertools.count,
) -> list[Any]:
    """Rotate worker bots round-robin, placing healthy bots ahead of cooled-down bots."""
    if not bots:
        return []
    offset = next(rr_counter) % len(bots)
    rotated = bots[offset:] + bots[:offset]
    healthy = [b for b in rotated if is_healthy(b)]
    cooled = [b for b in rotated if not is_healthy(b)]
    return healthy + cooled


def _order_bots_and_main(
    bots: list[Any],
    main_client: Any,
    *,
    include_main: bool,
    is_healthy: Callable[[Any], bool],
    rr_counter: itertools.count,
) -> list[Any]:
    """Place healthy bots, then healthy main, ahead of cooled-down bots and cooled-down main."""
    rotated = rotate_bots(bots, is_healthy, rr_counter)
    healthy_bots = [b for b in rotated if is_healthy(b)]
    cooled_bots = [b for b in rotated if not is_healthy(b)]
    ordered: list[Any] = list(healthy_bots)
    if include_main and is_healthy(main_client) and main_client not in ordered:
        ordered.append(main_client)
    ordered.extend(b for b in cooled_bots if b not in ordered)
    if include_main and main_client not in ordered:
        ordered.append(main_client)
    return ordered


def resolve_candidates(
    req: ClientRequest,
    *,
    main_client: Any,
    main_user_id: Optional[int],
    worker_bots: Sequence[Any],
    cooldown_until: dict[int, float],
    sender_cache: SenderMetadataCache,
    rr_counter: itertools.count,
    msg_obj: Any = None,
    raw_msg_id: Optional[int] = None,
    group_id: Optional[int] = None,
) -> list[Any]:
    """Compute ordered candidate clients honoring policy, sender ownership, and cooldowns."""
    resolved_main_uid = main_user_id or extract_self_id(main_client)
    excluded = set(req.routing.exclude_client_ids or ())
    main_usable = is_client_connected(main_client) and id(main_client) not in excluded
    active_bots = [
        bot for bot in worker_bots if is_client_connected(bot) and id(bot) not in excluded
    ]
    max_attempts = max(1, int(req.routing.max_attempts))
    now = time.monotonic()

    def _healthy(client: Any) -> bool:
        return float(cooldown_until.get(id(client), 0.0)) <= now

    if req.routing.policy == RoutingPolicy.MAIN_ONLY or not req.routing.allow_worker_bots:
        return [main_client] if main_usable else []

    if req.routing.policy == RoutingPolicy.WORKER_ROUND_ROBIN_THEN_MAIN:
        ordered = _order_bots_and_main(
            active_bots,
            main_client,
            include_main=main_usable,
            is_healthy=_healthy,
            rr_counter=rr_counter,
        )
        return ordered[:max_attempts]

    # OWNER_BOT_OR_MAIN: route bot-uploaded messages to owning bot -> main account.
    sender_id: Optional[int] = req.routing.known_sender_id
    is_bot_sender: bool = bool(req.routing.known_sender_is_bot)
    if sender_id is None and msg_obj is not None:
        sender_id, is_bot_sender = extract_msg_sender(msg_obj)
    if sender_id is None and group_id is not None and raw_msg_id is not None:
        cached = sender_cache.get(group_id, raw_msg_id)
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
        is_bot_sender or (resolved_main_uid is not None and sender_id != resolved_main_uid)
    ):
        return [main_client] if main_usable else []

    ordered = _order_bots_and_main(
        active_bots,
        main_client,
        include_main=bool(main_usable and req.routing.allow_main_fallback),
        is_healthy=_healthy,
        rr_counter=rr_counter,
    )
    return ordered[:max_attempts]
