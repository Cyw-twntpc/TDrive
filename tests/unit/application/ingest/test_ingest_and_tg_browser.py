"""Phase 4 tests covering TelegramBrowserService, FileStatusWatcher, SessionManager, and IngestService branches."""

import asyncio
import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core_app.application.auth.session_manager import SessionManager
from core_app.application.ingest.ingest_service import IngestService
from core_app.application.ingest.telegram_browser_service import TelegramBrowserService
from core_app.application.sync.file_status_watcher import FileStatusWatcher
from core_app.core.settings_manager import SettingsManager
from core_app.core.shared_state import SharedState


async def _aiter(items):
    for item in items:
        yield item


class TestTelegramBrowserService:
    def test_hidden_channel_ids_and_db_error_tolerance(self, in_memory_db):
        main_db = in_memory_db["main_db"]
        fwd_db = in_memory_db["forward_db"]
        with main_db.locked_connection() as conn:
            conn.execute(
                "INSERT INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) VALUES (1, -100501, 'SG1', '2026-01-01', 0, 1)"
            )
            conn.commit()
        with fwd_db.locked_connection() as conn:
            conn.execute(
                "INSERT INTO forward_channels (channel_index, telegram_channel_id, channel_title, created_at, msg_count, is_active) VALUES (1, -100601, 'FV1', '2026-01-01', 0, 1)"
            )
            conn.commit()

        ss = SimpleNamespace(
            group_id=-100101,
            relay_channel_id=-100201,
            active_telegram_group_id=-100301,
            group_id_map={1: -100401},
        )

        svc = TelegramBrowserService(ss, main_db=main_db, forward_db=fwd_db)
        hidden = svc.get_hidden_channel_ids()
        assert {-100101, -100201, -100301, -100401, -100501, -100601}.issubset(hidden)

        # Gracefully tolerate DB read errors
        broken_db = MagicMock()
        broken_db.locked_connection.side_effect = RuntimeError("db err")
        svc_broken = TelegramBrowserService(ss, main_db=broken_db, forward_db=fwd_db)
        with patch.object(svc_broken.forward_repo, "get_all_channel_ids", side_effect=RuntimeError("fwd err")):
            assert -100101 in svc_broken.get_hidden_channel_ids()

    @pytest.mark.asyncio
    async def test_list_dialogs_async_and_list_filters(self, in_memory_db):
        svc = TelegramBrowserService(
            SharedState(), main_db=in_memory_db["main_db"], forward_db=in_memory_db["forward_db"]
        )
        ss_dialogs = [
            SimpleNamespace(id=None, name="Bad", entity=SimpleNamespace()),
            SimpleNamespace(
                id=-100999, name="TDrive_Forward_Vault_1", is_channel=True, is_group=False, entity=SimpleNamespace()
            ),
            SimpleNamespace(
                id=-100998, name="TDrive_Share_Relay", is_channel=True, is_group=False, entity=SimpleNamespace()
            ),
            SimpleNamespace(
                id=1,
                name="Saved",
                is_channel=False,
                is_group=False,
                entity=SimpleNamespace(is_self=True, username=None),
                unread_count=0,
            ),
            SimpleNamespace(
                id=-10010,
                name="NewsChan",
                is_channel=True,
                is_group=False,
                entity=SimpleNamespace(is_self=False, username="news_feed", forum=False, noforwards=True),
                unread_count=3,
            ),
            SimpleNamespace(
                id=-10020,
                name="",
                is_channel=True,
                is_group=True,
                entity=SimpleNamespace(is_self=False, title="DevGroup", username="devgrp", forum=True),
                unread_count=0,
            ),
            SimpleNamespace(
                id=55,
                name="Alice",
                is_channel=False,
                is_group=False,
                entity=SimpleNamespace(is_self=False, username="alice_u"),
                unread_count=1,
            ),
        ]

        client = MagicMock()
        client.iter_dialogs = MagicMock(return_value=_aiter(ss_dialogs))
        all_items = await svc.list_dialogs(client)
        assert [d["type"] for d in all_items] == ["saved", "channel", "group", "private"]

        # List fallback + filter_type + username search_query
        client.iter_dialogs = MagicMock(return_value=ss_dialogs)
        ch_items = await svc.list_dialogs(client, filter_type="channel", search_query="news_feed")
        assert len(ch_items) == 1 and ch_items[0]["id"] == -10010 and ch_items[0]["noforwards"] is True
        assert await svc.list_dialogs(client, filter_type="channel", search_query="no_such_match") == []

    @pytest.mark.asyncio
    async def test_list_forum_topics_and_messages_and_media_classification(self, in_memory_db):
        streamer = MagicMock()
        streamer.get_tg_thumb_url.return_value = "http://127.0.0.1:9/tg_thumb/-10020/1"
        streamer.get_tg_preview_url.return_value = "http://127.0.0.1:9/tg_preview/-10020/1"
        svc = TelegramBrowserService(
            SharedState(),
            main_db=in_memory_db["main_db"],
            forward_db=in_memory_db["forward_db"],
            video_streamer=streamer,
        )

        client = AsyncMock()
        client.return_value = SimpleNamespace(
            topics=[
                SimpleNamespace(id=None, title="skip"),
                SimpleNamespace(id=7, title="Announcements", icon_color=123, closed=False),
                SimpleNamespace(id=8, title="", icon_color=None, closed=True),
            ]
        )
        topics = await svc.list_forum_topics(client, -10020)
        assert topics == [
            {"id": 7, "title": "Announcements", "icon_color": 123, "closed": False},
            {"id": 8, "title": "Topic 8", "icon_color": None, "closed": True},
        ]

        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        msgs = [
            None,
            SimpleNamespace(
                id=101,
                message="vid",
                date=now,
                media=object(),
                video=object(),
                file=SimpleNamespace(name="v.mp4", size=10, mime_type="video/mp4", duration=5.0, width=640, height=360),
                noforwards=False,
            ),
            SimpleNamespace(
                id=102,
                message="aud",
                date=now,
                media=object(),
                video=None,
                audio=None,
                voice=object(),
                file=SimpleNamespace(name="a.ogg", size=5, mime_type="audio/ogg"),
            ),
            SimpleNamespace(
                id=103,
                message="pic",
                date=now,
                media=object(),
                video=None,
                audio=None,
                voice=None,
                photo=object(),
                file=SimpleNamespace(name="p.jpg", size=5, mime_type="image/jpeg"),
            ),
            SimpleNamespace(
                id=104,
                message="mv",
                date=now,
                media=object(),
                video=None,
                audio=None,
                voice=None,
                photo=None,
                document=None,
                file=SimpleNamespace(name="mv.mkv", size=5, mime_type="video/x-matroska"),
            ),
            SimpleNamespace(
                id=105,
                message="ma",
                date=now,
                media=object(),
                video=None,
                audio=None,
                voice=None,
                photo=None,
                document=None,
                file=SimpleNamespace(name="ma.mp3", size=5, mime_type="audio/mpeg"),
            ),
            SimpleNamespace(
                id=106,
                message="mi",
                date=now,
                media=object(),
                video=None,
                audio=None,
                voice=None,
                photo=None,
                document=None,
                file=SimpleNamespace(name="mi.png", size=5, mime_type="image/png"),
            ),
            SimpleNamespace(
                id=107,
                message="doc",
                date=now,
                media=object(),
                video=None,
                audio=None,
                voice=None,
                photo=None,
                document=object(),
                file=SimpleNamespace(name="d.pdf", size=5, mime_type="application/pdf"),
            ),
            SimpleNamespace(
                id=108,
                message="empty_media",
                date=now,
                media=object(),
                video=None,
                audio=None,
                voice=None,
                photo=None,
                document=None,
                file=None,
            ),
            SimpleNamespace(id=109, message="plain", date=now, media=None, file=None),
        ]
        client.iter_messages = MagicMock(return_value=_aiter(msgs))
        res_all = await svc.list_messages(client, -10020, topic_id=7, search_query="q", limit=5)
        assert res_all["has_more"] is True
        assert res_all["next_offset_id"] == 109
        assert res_all["messages"][0]["thumb_url"].startswith("http://127.0.0.1:9/tg_thumb/")
        assert res_all["messages"][0]["preview_url"].startswith("http://127.0.0.1:9/tg_preview/")

        client.iter_messages = MagicMock(return_value=msgs)
        res_vid = await svc.list_messages(client, -10020, media_filter="video", limit=40)
        assert [m["msg_id"] for m in res_vid["messages"]] == [101, 104]
        assert res_vid["has_more"] is False

    def test_dialog_preview_pinned_participants_and_avatar_fields(self, in_memory_db):
        streamer = MagicMock()
        streamer.get_tg_avatar_url.side_effect = lambda eid: f"http://127.0.0.1:9/tg_avatar/{eid}"
        svc = TelegramBrowserService(
            SharedState(),
            main_db=in_memory_db["main_db"],
            forward_db=in_memory_db["forward_db"],
            video_streamer=streamer,
        )

        class ChatPhoto:
            pass

        class UserProfilePhotoEmpty:
            pass

        msg = SimpleNamespace(
            message="  hello \n   world  ",
            date=datetime.datetime(2026, 1, 1, 12, 0, 0),
            out=False,
            media=object(),
            photo=object(),
            sender=SimpleNamespace(first_name="Alice", last_name="Lee"),
        )
        entity = SimpleNamespace(
            title="DevGroup",
            photo=ChatPhoto(),
            participants_count=42,
            forum=True,
            username="devgrp",
            noforwards=True,
        )
        dialog = SimpleNamespace(
            id=-10020,
            name="DevGroup",
            entity=entity,
            is_channel=False,
            is_group=True,
            unread_count=3,
            pinned=True,
            message=msg,
            date=msg.date,
        )
        item = svc._dialog_to_dict(dialog, set(), "all", "")
        assert item["pinned"] is True
        assert item["participants_count"] == 42
        assert item["has_photo"] is True
        assert item["avatar_url"] == "http://127.0.0.1:9/tg_avatar/-10020"
        assert item["last_message_text"] == "hello world"
        assert item["last_message_media_type"] == "photo"
        assert item["last_message_date"] == msg.date.timestamp()
        assert item["last_message_out"] is False
        assert item["last_message_sender"] == "Alice Lee"

        entity_empty = SimpleNamespace(title="NoPhoto", photo=UserProfilePhotoEmpty(), participants_count="bad")
        dialog2 = SimpleNamespace(
            id=-10021,
            name="NoPhoto",
            entity=entity_empty,
            is_channel=True,
            is_group=False,
            unread_count=0,
        )
        item2 = svc._dialog_to_dict(dialog2, set(), "all", "")
        assert item2["has_photo"] is False
        assert item2["avatar_url"] == ""
        assert item2["participants_count"] is None
        assert item2["pinned"] is False
        assert item2["last_message_text"] == ""
        assert item2["last_message_media_type"] is None
        assert item2["last_message_out"] is False
        assert item2["last_message_sender"] == ""

    @pytest.mark.asyncio
    async def test_rich_message_fields_sticker_doc_poll_webpage_reply_and_service(self, in_memory_db):
        class DocumentAttributeSticker:
            def __init__(self, alt=""):
                self.alt = alt

        class MessageActionPinMessage:
            pass

        streamer = MagicMock()
        streamer.get_tg_thumb_url.side_effect = lambda cid, mid, full=False: (
            f"http://127.0.0.1:9/tg_thumb/{cid}/{mid}" + ("?full=1" if full else "")
        )
        streamer.get_tg_preview_url.side_effect = lambda cid, mid: f"http://127.0.0.1:9/tg_preview/{cid}/{mid}"
        streamer.get_tg_avatar_url.side_effect = lambda eid: f"http://127.0.0.1:9/tg_avatar/{eid}"
        svc = TelegramBrowserService(
            SharedState(),
            main_db=in_memory_db["main_db"],
            forward_db=in_memory_db["forward_db"],
            video_streamer=streamer,
        )
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        msgs = [
            SimpleNamespace(
                id=501,
                message="doc no thumb",
                date=now,
                media=object(),
                document=SimpleNamespace(attributes=[], thumbs=None),
                file=SimpleNamespace(name="no_thumb.pdf", size=10, mime_type="application/pdf"),
            ),
            SimpleNamespace(
                id=500,
                message="doc with thumb",
                date=now,
                media=object(),
                document=SimpleNamespace(attributes=[], thumbs=[object()]),
                file=SimpleNamespace(name="thumb.pdf", size=10, mime_type="application/pdf"),
            ),
            SimpleNamespace(
                id=499,
                message="",
                date=now,
                media=object(),
                sticker=SimpleNamespace(alt="😀"),
                document=SimpleNamespace(attributes=[DocumentAttributeSticker(alt="😀")], thumbs=[]),
                file=SimpleNamespace(name="s.webp", size=5, mime_type="image/webp"),
            ),
            SimpleNamespace(
                id=498,
                message="poll",
                date=now,
                media=SimpleNamespace(
                    poll=SimpleNamespace(
                        question="Best?",
                        closed=True,
                        quiz=True,
                        answers=[SimpleNamespace(text="A"), SimpleNamespace(text="B")],
                    ),
                    results=SimpleNamespace(
                        total_voters=4,
                        results=[SimpleNamespace(voters=3), SimpleNamespace(voters=1)],
                    ),
                ),
            ),
            SimpleNamespace(
                id=497,
                message="web",
                date=now,
                media=SimpleNamespace(
                    webpage=SimpleNamespace(
                        url="https://example.com",
                        site_name="Example",
                        title="Hello",
                        description="D" * 300,
                    )
                ),
            ),
            SimpleNamespace(id=496, message="", date=now, media=None, action=MessageActionPinMessage()),
            SimpleNamespace(
                id=495,
                message="reply text",
                date=now,
                out=True,
                media=object(),
                photo=object(),
                grouped_id=1234567890123456789,
                sender_id=777,
                sender=SimpleNamespace(first_name="Alice", last_name="Lee", photo=object()),
                reply_to=SimpleNamespace(reply_to_msg_id=480),
            ),
            SimpleNamespace(
                id=493,
                message="second reply",
                date=now,
                media=None,
                reply_to=SimpleNamespace(reply_to_msg_id=480),
            ),
        ]
        client = MagicMock()
        client.iter_messages = MagicMock(return_value=_aiter(msgs))
        client.get_messages = AsyncMock(
            return_value=[SimpleNamespace(id=480, message="Original text", sender=SimpleNamespace(title="Bob"))]
        )
        res = await svc.list_messages(client, -10020, limit=40)
        by_id = {m["msg_id"]: m for m in res["messages"]}

        assert by_id[501]["thumb_url"] == ""
        assert by_id[500]["thumb_url"] == "http://127.0.0.1:9/tg_thumb/-10020/500"
        assert by_id[501]["full_image_url"] == ""
        assert by_id[499]["media_type"] is None
        assert by_id[499]["media_subtype"] == "sticker"
        assert by_id[499]["has_media"] is False
        assert by_id[499]["sticker_alt"] == "😀"
        assert by_id[499]["thumb_url"] != ""
        assert by_id[498]["media_subtype"] == "poll"
        assert by_id[498]["poll"] == {
            "question": "Best?",
            "closed": True,
            "quiz": True,
            "total_voters": 4,
            "options": [
                {"text": "A", "voters": 3, "percent": 75},
                {"text": "B", "voters": 1, "percent": 25},
            ],
        }
        assert by_id[497]["media_subtype"] == "webpage"
        assert len(by_id[497]["webpage"]["description"]) == 240
        assert by_id[497]["webpage"]["title"] == "Hello"
        assert by_id[496]["media_subtype"] == "service"
        assert by_id[496]["service_text"] == "Pinned a message"
        reply_msg = by_id[495]
        assert reply_msg["is_outgoing"] is True
        assert reply_msg["sender_id"] == 777
        assert reply_msg["sender_name"] == "Alice Lee"
        assert reply_msg["sender_avatar_url"] == "http://127.0.0.1:9/tg_avatar/777"
        assert isinstance(reply_msg["grouped_id"], str)
        assert reply_msg["grouped_id"] == "1234567890123456789"
        assert reply_msg["reply_to_msg_id"] == 480
        assert reply_msg["reply_preview"] == {
            "msg_id": 480,
            "sender_name": "Bob",
            "text": "Original text",
            "media_subtype": None,
        }
        client.get_messages.assert_awaited_once_with(-10020, ids=[480])
        required_keys = {
            "msg_id",
            "chat_id",
            "text",
            "date",
            "has_media",
            "media_type",
            "file_name",
            "file_size",
            "mime_type",
            "duration_sec",
            "width",
            "height",
            "noforwards",
            "thumb_url",
            "preview_url",
            "media_subtype",
            "is_outgoing",
            "sender_id",
            "sender_name",
            "sender_avatar_url",
            "grouped_id",
            "reply_to_msg_id",
            "reply_preview",
            "forwarded_from",
            "full_image_url",
            "audio_title",
            "audio_performer",
            "sticker_alt",
            "poll",
            "webpage",
            "service_text",
        }
        assert required_keys.issubset(reply_msg.keys())

        # A failing batched reply RPC must never fail list_messages; preview stays None.
        client.get_messages = AsyncMock(side_effect=RuntimeError("rpc down"))
        client.iter_messages = MagicMock(return_value=_aiter([msgs[-1]]))
        res_err = await svc.list_messages(client, -10020, limit=40, force_refresh=True)
        assert res_err["messages"][0]["reply_to_msg_id"] == 480
        assert res_err["messages"][0]["reply_preview"] is None

    @pytest.mark.asyncio
    async def test_webpage_message_with_photo_doc_properties_is_not_media(self, in_memory_db):
        class MessageMediaWebPage:
            def __init__(self, webpage):
                self.webpage = webpage

        streamer = MagicMock()
        streamer.get_tg_thumb_url.return_value = "http://127.0.0.1:9/tg_thumb/-10040/601"
        svc = TelegramBrowserService(
            SharedState(),
            main_db=in_memory_db["main_db"],
            forward_db=in_memory_db["forward_db"],
            video_streamer=streamer,
        )
        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        webpage = SimpleNamespace(
            url="https://example.com/article",
            site_name="Example",
            title="Article title",
            description="Article description",
            photo=SimpleNamespace(id=1),
            document=SimpleNamespace(id=2),
        )
        media = MessageMediaWebPage(webpage)
        webpage_msg = SimpleNamespace(
            id=601,
            message="Check https://example.com/article",
            date=now,
            media=media,
            # Real Telethon Message.photo/document properties forward into the WebPage preview.
            photo=webpage.photo,
            document=webpage.document,
            file=None,
        )
        plain_photo = SimpleNamespace(
            id=602,
            message="real photo",
            date=now,
            media=object(),
            photo=object(),
            document=None,
            file=SimpleNamespace(name="real.jpg", size=10, mime_type="image/jpeg"),
        )
        assert svc._is_webpage_message(webpage_msg) is True
        assert svc._is_webpage_message(plain_photo) is False
        client = MagicMock()
        client.iter_messages = MagicMock(return_value=_aiter([webpage_msg]))
        res = await svc.list_messages(client, -10040, limit=40)
        item = res["messages"][0]
        assert item["media_type"] is None
        assert item["media_subtype"] == "webpage"
        assert item["has_media"] is False
        assert item["thumb_url"] == ""
        assert item["full_image_url"] == ""
        assert item["webpage"]["url"] == "https://example.com/article"
        streamer.get_tg_thumb_url.assert_not_called()

    @pytest.mark.asyncio
    async def test_dialog_page_and_message_cache_pagination_and_force_refresh(self, in_memory_db):
        svc = TelegramBrowserService(
            SharedState(), main_db=in_memory_db["main_db"], forward_db=in_memory_db["forward_db"]
        )
        base = datetime.datetime(2026, 1, 10, 12, 0, 0, tzinfo=datetime.timezone.utc)

        def _make_dialog(idx, ts):
            return SimpleNamespace(
                id=-30000 - idx,
                name=f"Chat {idx}",
                entity=SimpleNamespace(is_self=False, title=f"Chat {idx}", username=f"chat{idx}", forum=False),
                is_channel=True,
                is_group=False,
                unread_count=0,
                pinned=False,
                date=ts,
                message=None,
            )

        page1 = [_make_dialog(i, base + datetime.timedelta(seconds=(24 - i))) for i in range(25)]
        page2 = [_make_dialog(100 + i, base - datetime.timedelta(seconds=60 * (i + 1))) for i in range(10)]

        def _iter_dialogs(**kwargs):
            if kwargs.get("offset_date") is not None:
                return _aiter(page2)
            return _aiter(page1)

        client = MagicMock()
        client.iter_dialogs = MagicMock(side_effect=_iter_dialogs)
        res1 = await svc.list_dialogs_page(client, limit=25)
        assert len(res1["dialogs"]) == 25
        assert res1["has_more"] is True
        assert res1["next_offset_date"] == pytest.approx(base.timestamp())
        assert res1["from_cache"] is False
        assert client.iter_dialogs.call_count == 1

        cached = await svc.list_dialogs_page(client, limit=25)
        assert {k: cached[k] for k in ("dialogs", "next_offset_date", "has_more")} == {
            k: res1[k] for k in ("dialogs", "next_offset_date", "has_more")
        }
        assert cached["from_cache"] is True
        assert cached["cache_stale"] is False
        assert client.iter_dialogs.call_count == 1

        forced = await svc.list_dialogs_page(client, limit=25, force_refresh=True)
        assert forced == res1
        assert client.iter_dialogs.call_count == 2

        res2 = await svc.list_dialogs_page(client, limit=25, offset_date=res1["next_offset_date"])
        assert len(res2["dialogs"]) == 10
        assert res2["has_more"] is False
        assert res2["next_offset_date"] == 0.0
        assert client.iter_dialogs.call_count == 3
        offset_kwargs = client.iter_dialogs.call_args_list[-1].kwargs
        assert offset_kwargs["limit"] == 25
        assert offset_kwargs["ignore_pinned"] is True
        expected_dt = datetime.datetime.fromtimestamp(base.timestamp(), tz=datetime.timezone.utc)
        assert offset_kwargs["offset_date"] == expected_dt

        svc.invalidate_cache()
        await svc.list_dialogs_page(client, limit=25)
        assert client.iter_dialogs.call_count == 4

        now = datetime.datetime(2026, 1, 1, 12, 0, 0)
        raw_msgs = [
            SimpleNamespace(
                id=900 + i,
                message=f"m{i}",
                date=now,
                media=object(),
                video=None,
                audio=None,
                voice=None,
                photo=object(),
                document=None,
                file=SimpleNamespace(name=f"p{i}.jpg", size=10, mime_type="image/jpeg"),
            )
            for i in range(3)
        ]
        msg_client = MagicMock()
        msg_client.iter_messages = MagicMock(side_effect=lambda *a, **kw: _aiter(raw_msgs))
        msg_res = await svc.list_messages(msg_client, -10050, limit=40)
        assert [m["msg_id"] for m in msg_res["messages"]] == [900, 901, 902]
        assert msg_res["from_cache"] is False
        assert msg_client.iter_messages.call_count == 1

        msg_cached = await svc.list_messages(msg_client, -10050, limit=40)
        assert {k: msg_cached[k] for k in ("messages", "next_offset_id", "has_more")} == {
            k: msg_res[k] for k in ("messages", "next_offset_id", "has_more")
        }
        assert msg_cached["from_cache"] is True
        assert msg_cached["cache_stale"] is False
        assert msg_client.iter_messages.call_count == 1

        msg_forced = await svc.list_messages(msg_client, -10050, limit=40, force_refresh=True)
        assert msg_forced == msg_res
        assert msg_client.iter_messages.call_count == 2

        svc.invalidate_cache(chat_id=-10050)
        await svc.list_messages(msg_client, -10050, limit=40)
        assert msg_client.iter_messages.call_count == 3

    @pytest.mark.asyncio
    async def test_resolve_tg_link_target_and_original_source(self, in_memory_db):
        svc = TelegramBrowserService(
            SharedState(), main_db=in_memory_db["main_db"], forward_db=in_memory_db["forward_db"]
        )

        assert svc.resolve_tg_link("") is None
        assert svc.resolve_tg_link("https://example.com/x") is None
        assert svc.resolve_tg_link("tg://join?invite=abc") is None
        assert svc.resolve_tg_link("tg://resolve?domain=mychan&post=12&thread=3") == {
            "chat_id": None,
            "username": "mychan",
            "msg_id": 12,
            "topic_id": 3,
        }
        assert svc.resolve_tg_link("https://t.me/c/123456/7/89") == {
            "chat_id": -100123456,
            "username": None,
            "topic_id": 7,
            "msg_id": 89,
        }
        assert svc.resolve_tg_link("https://t.me/c/123456/89") == {
            "chat_id": -100123456,
            "username": None,
            "topic_id": None,
            "msg_id": 89,
        }
        assert svc.resolve_tg_link("https://t.me/s/public_chan/55") == {
            "chat_id": None,
            "username": "public_chan",
            "topic_id": None,
            "msg_id": 55,
        }
        assert svc.resolve_tg_link("https://t.me/public_chan/4/55") == {
            "chat_id": None,
            "username": "public_chan",
            "topic_id": 4,
            "msg_id": 55,
        }

        client = MagicMock()
        client.get_peer_id = AsyncMock(return_value=-100777)
        assert (await svc.resolve_tg_target(client, "https://t.me/public_chan/55"))["chat_id"] == -100777
        assert (await svc.resolve_tg_target(client, "https://t.me/c/123/4"))["chat_id"] == -100123

        client_no_peer = SimpleNamespace(get_entity=AsyncMock(return_value="ent"))
        with patch(
            "core_app.application.ingest.telegram_browser_service.telethon_utils.get_peer_id", return_value=-100888
        ):
            assert (await svc.resolve_tg_target(client_no_peer, "https://t.me/public_chan/55"))["chat_id"] == -100888

        client.get_peer_id = AsyncMock(side_effect=ValueError("not found"))
        assert await svc.resolve_tg_target(client, "https://t.me/missing_chan/1") is None

        # Original source lookup branches
        with patch.object(svc.file_repo, "get_file_details", return_value=None):
            assert svc.get_original_source_for_file(1) is None
        with (
            patch.object(svc.file_repo, "get_file_details", return_value={"forward_key": "fk1"}),
            patch.object(svc.forward_repo, "get_media_by_key", return_value=None),
        ):
            assert svc.get_original_source_for_file(1) is None
        with (
            patch.object(svc.file_repo, "get_file_details", return_value={"forward_key": "fk1"}),
            patch.object(
                svc.forward_repo,
                "get_media_by_key",
                return_value={
                    "forward_key": "fk1",
                    "src_chat_id": -1005,
                    "src_msg_id": 9,
                    "media_type": "video",
                    "channel_index": 1,
                },
            ),
        ):
            assert svc.get_original_source_for_file(1)["src_msg_id"] == 9

    @pytest.mark.asyncio
    async def test_dialog_unread_fields_dimensions_service_actor_and_bidirectional_paging(self, in_memory_db):
        svc = TelegramBrowserService(
            SharedState(),
            main_db=in_memory_db["main_db"],
            forward_db=in_memory_db["forward_db"],
        )

        # 1. _dialog_to_dict extracts read_inbox_max_id and top_message_id from dialog.dialog
        dlg = SimpleNamespace(
            id=-100501,
            name="Unread Channel",
            is_channel=True,
            is_group=False,
            unread_count=7,
            pinned=False,
            entity=SimpleNamespace(forum=False, username="unread_ch", noforwards=False, participants_count=42),
            dialog=SimpleNamespace(read_inbox_max_id=100, top_message=107),
            message=SimpleNamespace(id=107, text="latest", date=1700000100, out=False),
        )
        mapped = svc._dialog_to_dict(dlg, set(), "all", "")
        assert mapped is not None
        assert mapped["read_inbox_max_id"] == 100
        assert mapped["top_message_id"] == 107

        # 2. _extract_media_dimensions fallbacks: photo.sizes, DocumentAttributeImageSize, document.thumbs
        photo_msg = SimpleNamespace(
            photo=SimpleNamespace(sizes=[SimpleNamespace(w=320, h=240), SimpleNamespace(w=1280, h=720)]),
            document=None,
        )
        assert svc._extract_media_dimensions(photo_msg, SimpleNamespace(width=0, height=0)) == (1280, 720)

        class DocumentAttributeImageSize:
            def __init__(self, w, h):
                self.w = w
                self.h = h

        doc_attr_msg = SimpleNamespace(
            photo=None,
            document=SimpleNamespace(attributes=[DocumentAttributeImageSize(800, 600)], thumbs=[]),
        )
        assert svc._extract_media_dimensions(doc_attr_msg, None) == (800, 600)

        doc_thumb_msg = SimpleNamespace(
            photo=None,
            document=SimpleNamespace(
                attributes=[], thumbs=[SimpleNamespace(w=160, h=120), SimpleNamespace(w=640, h=480)]
            ),
        )
        assert svc._extract_media_dimensions(doc_thumb_msg, None) == (640, 480)

        # 3. _extract_service_text actor prefix vs neutral fallback
        class MessageActionPinMessage:
            pass

        class MessageActionChatJoinedByLink:
            pass

        pin_no_sender = SimpleNamespace(action=MessageActionPinMessage(), sender=None)
        pin_with_sender = SimpleNamespace(
            action=MessageActionPinMessage(),
            sender=SimpleNamespace(first_name="Alice", last_name="Lee"),
        )
        join_with_sender = SimpleNamespace(
            action=MessageActionChatJoinedByLink(),
            sender=SimpleNamespace(first_name="Bob", last_name=""),
        )
        assert svc._extract_service_text(pin_no_sender) == "Pinned a message"
        assert svc._extract_service_text(pin_with_sender) == "Alice Lee pinned a message"
        assert svc._extract_service_text(join_with_sender) == "Bob joined the group via invite link"

        # 4. Bidirectional paging: unread_after_msg_id window + empty fallback + min_id newer page
        def _mk_msg(mid):
            return SimpleNamespace(
                id=mid,
                text=f"m{mid}",
                date=1700000000 + mid,
                media=None,
                out=False,
                noforwards=False,
            )

        all_msgs = [_mk_msg(i) for i in range(1, 21)]
        seen_calls = []

        class _BidiClient:
            def iter_messages(self, _cid, **kwargs):
                seen_calls.append(dict(kwargs))
                limit = int(kwargs.get("limit", 40))
                offset_id = int(kwargs.get("offset_id", 0))
                min_id = int(kwargs.get("min_id", 0))
                reverse = bool(kwargs.get("reverse", False))

                async def _gen():
                    if reverse and min_id > 0:
                        items = [m for m in all_msgs if m.id > min_id][:limit]
                    elif offset_id > 0:
                        items = [m for m in reversed(all_msgs) if m.id < offset_id][:limit]
                    else:
                        items = list(reversed(all_msgs))[:limit]
                    for it in items:
                        yield it

                return _gen()

        unread_res = await svc.list_messages(_BidiClient(), -100501, limit=12, unread_after_msg_id=10)
        assert unread_res["first_unread_msg_id"] == 11
        assert unread_res["has_more"] is True
        assert unread_res["has_more_newer"] is True
        assert unread_res["newer_offset_id"] == 18
        assert [m["msg_id"] for m in unread_res["messages"]] == sorted(
            [m["msg_id"] for m in unread_res["messages"]], reverse=True
        )

        # Empty unread window (unread_after >= top msg id) falls back to latest messages
        fallback_res = await svc.list_messages(_BidiClient(), -100501, limit=6, unread_after_msg_id=99)
        assert fallback_res["first_unread_msg_id"] == 0
        assert fallback_res["has_more_newer"] is False
        assert fallback_res["messages"][0]["msg_id"] == 20

        # min_id forward pagination returns descending items with newer_offset_id
        newer_res = await svc.list_messages(_BidiClient(), -100501, limit=5, min_id=15)
        assert [m["msg_id"] for m in newer_res["messages"]] == [20, 19, 18, 17, 16]
        assert newer_res["has_more_newer"] is True
        assert newer_res["newer_offset_id"] == 20
        assert newer_res["has_more"] is False


class TestFileStatusWatcherAndSessionManager:
    @pytest.mark.asyncio
    async def test_file_status_watcher_lifecycle_and_batch_checks(self, tmp_path):
        loop = asyncio.get_running_loop()

        class _FakeDB:
            def __init__(self):
                self.batch_err = None
                self.single_err = None

            def check_folders_exist_batch(self, ids):
                if self.batch_err:
                    raise self.batch_err
                return {10} if 10 in ids else set()

            def check_folder_exists(self, fid):
                if self.single_err:
                    raise self.single_err
                return fid == 10

        db = _FakeDB()
        seen_changes = []

        watcher = FileStatusWatcher(loop, db, seen_changes.append, check_interval=0.02)
        watcher.add_watch("empty", None, "local")
        f_ok = tmp_path / "ok.txt"
        f_ok.write_text("x", encoding="utf-8")
        watcher.load_initial_watches(
            uploads={
                "u1": {"status": "completed", "parent_id": 10},
                "u2": {"status": "completed", "parent_id": "bad"},
                "u3": {"status": "completed", "parent_id": "root"},
            },
            downloads={
                "d1": {"status": "completed", "save_path": str(f_ok)},
                "d2": {"status": "pending", "save_path": str(f_ok)},
            },
        )
        watcher.start()
        await asyncio.sleep(0.06)
        watcher.stop()
        statuses = watcher.get_all_statuses()
        assert statuses["u1"] is True
        assert statuses["u2"] is False
        assert statuses["u3"] is True
        assert statuses["d1"] is True
        watcher.remove_watch("d1")
        assert "d1" not in watcher.get_all_statuses()

        # Batch error fallback + _check_remote_exists branches
        db.batch_err = RuntimeError("batch fail")
        db.single_err = RuntimeError("single fail")
        changes = watcher._run_checks([("x", {"type": "remote", "target": 99})])
        assert changes == [{"id": "x", "exists": False}]
        assert watcher._check_remote_exists("root") is True

    def test_session_manager_validation_load_and_save_errors(self, tmp_path):
        # conftest replaces get_session_path with an isolated redirect; restore real validation briefly for unit testing
        sm = SettingsManager(settings_dir=str(tmp_path), settings_filename="s.json")
        target_path = str(tmp_path / "user_12345.session.enc")
        with (
            patch("core_app.application.auth.session_manager.SettingsManager", return_value=sm),
            patch.object(
                SessionManager,
                "get_session_path",
                side_effect=[
                    ValueError("Invalid api_id type: bool"),
                    target_path,
                    target_path,
                    target_path,
                    target_path,
                    target_path,
                    target_path,
                ],
            ),
        ):
            assert SessionManager.load_session(True).save() == ""
            assert SessionManager.load_session(12345).save() == ""

            # Existing session file: invalid data / OSError / generic exception
            open(target_path, "w", encoding="utf-8").write("corrupt")
            with patch("core_app.application.auth.session_manager.migrate_secure_file_if_legacy", return_value=None):
                assert SessionManager.load_session(12345).save() == ""
            with patch(
                "core_app.application.auth.session_manager.migrate_secure_file_if_legacy", side_effect=OSError("io")
            ):
                assert SessionManager.load_session(12345).save() == ""
            with patch(
                "core_app.application.auth.session_manager.migrate_secure_file_if_legacy",
                side_effect=RuntimeError("bad"),
            ):
                assert SessionManager.load_session(12345).save() == ""

            # Empty session save returns False
            empty_sess = MagicMock(save=MagicMock(return_value=""))
            assert SessionManager.save_session(empty_sess, 12345) is False

            # Save exception cleans temp file and returns False
            good_sess = MagicMock(save=MagicMock(return_value="SESSION_STRING"))
            with (
                patch("core_app.core.crypto_handler.encrypt_secure_data", return_value="ENC_DATA"),
                patch("os.replace", side_effect=OSError("replace fail")),
            ):
                assert SessionManager.save_session(good_sess, 12345) is False


class TestIngestServiceUncoveredBranches:
    @pytest.mark.asyncio
    async def test_ingest_service_parse_and_cancel_and_update_error_paths(self, in_memory_db, tmp_path):
        ss = SharedState()
        sm = SettingsManager(settings_dir=str(tmp_path), settings_filename="ing.json")
        svc = IngestService(
            ss,
            in_memory_db["main_db"],
            in_memory_db["forward_db"],
            in_memory_db["transfer_db"],
            None,
            None,
            MagicMock(),
            settings_manager=sm,
        )
        # Empty / invalid URL
        res_empty = await svc.parse_url("")
        assert res_empty["success"] is False
        # Telegram link routed cleanly
        res_tg = await svc.parse_url("https://t.me/c/123456/78")
        assert isinstance(res_tg, dict) and res_tg.get("route") or res_tg.get("success") is not None
        # Cancel unknown task
        res_cancel = await svc.cancel_ingest_task("nonexistent_task")
        assert isinstance(res_cancel, dict)
        # Task log missing returns non-fatal dict
        log_res = svc.get_ingest_task_log("nonexistent_task")
        assert isinstance(log_res, dict)
        # Tools status structure includes ffmpeg/ytdlp/deno
        tools = svc.get_ingest_tools_status()
        assert "ffmpeg" in tools and "ytdlp" in tools and "deno" in tools
        # Missing tools check when ytdlp update fails
        with patch.object(
            svc.ytdlp_manager, "update_ytdlp", AsyncMock(return_value={"success": False, "error": "net"})
        ):
            upd = await svc.update_ytdlp(force=True)
            assert upd["success"] is False
