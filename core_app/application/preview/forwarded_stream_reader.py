"""Direct 4 KB-aligned MTProto reader for forwarded Telegram channel messages."""

import asyncio
import contextlib
import io
from collections import OrderedDict
from typing import Any


class ForwardedStreamReader:
    """Streams byte ranges directly from forwarded Telegram messages with message caching."""

    MAX_CACHE_ENTRIES = 64

    def __init__(self, buffer):
        self._buffer = buffer
        self.forwarded_msg_cache: OrderedDict[str, Any] = OrderedDict()

    def clear(self) -> None:
        self.forwarded_msg_cache.clear()

    async def read_forwarded(
        self,
        forward_key: str,
        offset: int,
        length: int,
        file_size: int,
        *,
        realtime_demand: bool = True,
    ) -> bytes:
        """Stream a byte range directly from a forwarded Telegram channel message."""
        file_size = int(file_size or 0)
        offset = int(offset)
        length = int(length)
        if length <= 0 or file_size <= 0 or offset >= file_size:
            return b""

        end_offset = min(offset + length, file_size)
        needed = end_offset - offset
        if needed <= 0:
            return b""

        shared_state = getattr(self._buffer, "shared_state", None)
        hub = getattr(shared_state, "client_hub", None) if shared_state is not None else None
        from core_app.infrastructure.telegram.client_hub import TelegramClientHub

        if isinstance(hub, TelegramClientHub) and getattr(hub, "_main_client", None) is not None:
            from core_app.infrastructure.telegram.client_hub import (
                ClientOp,
                ClientPriority,
                RequestScope,
                RoutingPolicy,
                ThrottleLane,
            )

            priority = (
                ClientPriority.P1_INTERACTIVE_UI
                if realtime_demand
                else ClientPriority.P5_BACKGROUND_MAINTENANCE
            )
            key_str = str(forward_key)
            buf = io.BytesIO()
            msg = self.forwarded_msg_cache.get(key_str)
            if msg is not None:
                self.forwarded_msg_cache.move_to_end(key_str)
            else:
                media_rec = await asyncio.to_thread(
                    self._buffer._get_metadata_port().get_forwarded_media_by_key, key_str
                )
                if not media_rec:
                    raise KeyError(f"Forwarded media record {key_str} not found")
                msg = await hub.execute(
                    {
                        "source": "stream.forwarded",
                        "priority": priority,
                        "op": ClientOp.GET_MESSAGES,
                        "target": {
                            "scope": RequestScope.FORWARDED_CHANNEL,
                            "channel_id": int(media_rec["telegram_channel_id"]),
                            "raw_msg_id": int(media_rec["forward_msg_id"]),
                        },
                        "routing": {
                            "policy": RoutingPolicy.MAIN_ONLY,
                            "allow_worker_bots": False,
                        },
                        "traffic": {"trigger_bg_throttle": bool(realtime_demand)},
                    }
                )
                if not msg or not getattr(msg, "media", None):
                    raise IOError(f"Forwarded message missing media for forward_key={key_str}")
                self.forwarded_msg_cache[key_str] = msg
                while len(self.forwarded_msg_cache) > self.MAX_CACHE_ENTRIES:
                    self.forwarded_msg_cache.popitem(last=False)

            main_client = getattr(shared_state, "client", None)
            if main_client is None:
                raise ConnectionError("Telegram client not connected")

            align = 4096
            aligned_offset = (offset // align) * align
            skip = offset - aligned_offset
            req_size = max(64 * 1024, min(512 * 1024, ((skip + needed + align - 1) // align) * align))

            throttle = getattr(hub, "throttle", None)
            release_throttle = (
                throttle.begin_demand(ThrottleLane.DOWNLOAD, "stream_forwarded_chunk")
                if (realtime_demand and throttle is not None and callable(getattr(throttle, "begin_demand", None)))
                else (lambda: None)
            )
            try:
                async with hub.acquire_slot(main_client, priority=priority):
                    stream = main_client.iter_download(msg.media, offset=aligned_offset, request_size=req_size)
                    try:
                        async for chunk in stream:
                            raw = bytes(chunk)
                            if not raw:
                                continue
                            if skip > 0:
                                if len(raw) <= skip:
                                    skip -= len(raw)
                                    continue
                                raw = raw[skip:]
                                skip = 0
                            take = min(len(raw), needed - buf.tell())
                            if take > 0:
                                buf.write(raw[:take])
                            if buf.tell() >= needed:
                                break
                    finally:
                        if hasattr(stream, "aclose"):
                            try:
                                await stream.aclose()
                            except Exception:
                                pass
                        elif hasattr(stream, "close"):
                            try:
                                await stream.close()
                            except Exception:
                                pass
            finally:
                release_throttle()
            return buf.getvalue()

        candidates = self._buffer._select_stream_clients()
        if not candidates:
            raise ConnectionError("Telegram client not connected")
        client = candidates[0]

        key_str = str(forward_key)
        buf = io.BytesIO()
        demand_ctx = (
            self._buffer._realtime_demand("stream_forwarded_chunk")
            if realtime_demand
            else contextlib.nullcontext()
        )
        async with demand_ctx:
            msg = self.forwarded_msg_cache.get(key_str)
            if msg is not None:
                self.forwarded_msg_cache.move_to_end(key_str)
            else:
                media_rec = await asyncio.to_thread(
                    self._buffer._get_metadata_port().get_forwarded_media_by_key, key_str
                )
                if not media_rec:
                    raise KeyError(f"Forwarded media record {key_str} not found")
                msgs = await client.get_messages(
                    int(media_rec["telegram_channel_id"]),
                    ids=int(media_rec["forward_msg_id"]),
                )
                msg = msgs[0] if isinstance(msgs, (list, tuple)) and msgs else msgs
                if not msg or not getattr(msg, "media", None):
                    raise IOError(f"Forwarded message missing media for forward_key={key_str}")
                self.forwarded_msg_cache[key_str] = msg
                while len(self.forwarded_msg_cache) > self.MAX_CACHE_ENTRIES:
                    self.forwarded_msg_cache.popitem(last=False)

            # Align Telethon offset down to 4 KB boundary for reliable MTProto slice alignment.
            align = 4096
            aligned_offset = (offset // align) * align
            skip = offset - aligned_offset
            req_size = max(64 * 1024, min(512 * 1024, ((skip + needed + align - 1) // align) * align))

            stream = client.iter_download(msg.media, offset=aligned_offset, request_size=req_size)
            try:
                async for chunk in stream:
                    raw = bytes(chunk)
                    if not raw:
                        continue
                    if skip > 0:
                        if len(raw) <= skip:
                            skip -= len(raw)
                            continue
                        raw = raw[skip:]
                        skip = 0
                    take = min(len(raw), needed - buf.tell())
                    if take > 0:
                        buf.write(raw[:take])
                    if buf.tell() >= needed:
                        break
            finally:
                if hasattr(stream, "aclose"):
                    try:
                        await stream.aclose()
                    except Exception:
                        pass
                elif hasattr(stream, "close"):
                    try:
                        await stream.close()
                    except Exception:
                        pass

        return buf.getvalue()
