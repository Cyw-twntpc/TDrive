"""Unit tests for encrypted TelegramHistoryCache, SWR browser caching, diagnostics, and image-file classification."""

import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core_app.application.ingest.telegram_browser_service import TelegramBrowserService
from core_app.application.ingest.telegram_history_cache import TelegramHistoryCache
from core_app.core.errors import ErrorCode
from core_app.core.shared_state import SharedState
from core_app.presentation.web_bridge.service_diagnostics import (
    clear_service_preview_cache,
    collect_system_diagnostics,
)
from core_app.presentation.web_bridge.service_mixins.system_ingest_mixin import SystemIngestServiceMixin


class _FakeStreamer:
    def __init__(self, port: int, token: str):
        self.port = port
        self.token = token

    def get_tg_avatar_url(self, entity_id: int) -> str:
        return f"http://127.0.0.1:{self.port}/tg_avatar/{entity_id}?token={self.token}"

    def get_tg_thumb_url(self, chat_id: int, msg_id: int, full: bool = False) -> str:
        suffix = "&full=1" if full else ""
        return f"http://127.0.0.1:{self.port}/tg_thumb/{chat_id}/{msg_id}?token={self.token}{suffix}"

    def get_tg_preview_url(self, chat_id: int, msg_id: int) -> str:
        return f"http://127.0.0.1:{self.port}/tg_preview/{chat_id}/{msg_id}?token={self.token}"


class TestTelegramHistoryCache:
    def test_encrypted_round_trip_and_account_isolation(self, tmp_path):
        db_path = tmp_path / "tg_history_cache.db"
        cache = TelegramHistoryCache(db_path=db_path)
        try:
            secret_text = "ULTRA_SECRET_CHAT_MESSAGE_98765"
            cache.put(123456, "messages", "k1", {"messages": [{"text": secret_text}]})
            cache.put(654321, "messages", "k1", {"messages": [{"text": "OTHER_ACCOUNT"}]})

            # Plaintext message content and raw api_id must never appear on disk.
            raw_bytes = db_path.read_bytes()
            wal_path = tmp_path / "tg_history_cache.db-wal"
            if wal_path.exists():
                raw_bytes += wal_path.read_bytes()
            assert secret_text.encode("utf-8") not in raw_bytes
            assert b"123456" not in raw_bytes

            hit_a = cache.get(123456, "messages", "k1")
            hit_b = cache.get(654321, "messages", "k1")
            assert hit_a is not None and hit_a[0]["messages"][0]["text"] == secret_text
            assert hit_b is not None and hit_b[0]["messages"][0]["text"] == "OTHER_ACCOUNT"
            assert hit_a[1] >= 0.0
            assert cache.get_total_size() > 0
        finally:
            cache.close()

    def test_falsy_api_id_is_noop_without_creating_db(self, tmp_path):
        db_path = tmp_path / "should_not_exist.db"
        cache = TelegramHistoryCache(db_path=db_path)
        try:
            assert cache.get(None, "dialogs", "k") is None
            assert cache.get("", "dialogs", "k") is None
            cache.put(None, "dialogs", "k", {"dialogs": []})
            cache.put("", "dialogs", "k", {"dialogs": []})
            assert not db_path.exists()
            assert cache.get_total_size() == 0
        finally:
            cache.close()

    def test_lru_eviction_corrupt_row_invalidate_and_clear(self, tmp_path):
        import time

        db_path = tmp_path / "evict.db"
        cache = TelegramHistoryCache(db_path=db_path)
        cache.MAX_ENTRIES = 2
        try:
            cache.put(111, "messages", "1|None|all||0|40", {"v": 1})
            time.sleep(0.02)
            cache.put(111, "messages", "2|None|all||0|40", {"v": 2})
            time.sleep(0.02)
            # Touch key 1 so key 2 becomes LRU.
            assert cache.get(111, "messages", "1|None|all||0|40")[0] == {"v": 1}
            time.sleep(0.02)
            cache.put(111, "messages", "3|None|all||0|40", {"v": 3})
            assert cache.get(111, "messages", "2|None|all||0|40") is None
            assert cache.get(111, "messages", "1|None|all||0|40")[0] == {"v": 1}
            assert cache.get(111, "messages", "3|None|all||0|40")[0] == {"v": 3}

            # Corrupt blob fails open and removes the bad row.
            with cache._lock:
                conn = cache._ensure_conn()
                conn.execute(
                    "UPDATE tg_cache_entries SET payload = ? WHERE cache_key = ?",
                    (b"not-valid-gcm", "1|None|all||0|40"),
                )
                conn.commit()
            assert cache.get(111, "messages", "1|None|all||0|40") is None

            # Prefix invalidation deletes only matching keys.
            assert cache.invalidate(scope="messages", key_prefix="3|") == 1
            assert cache.get(111, "messages", "3|None|all||0|40") is None

            cache.put(111, "dialogs", "all", {"dialogs": [{"id": 1}]})
            cleared = cache.clear_all()
            assert cleared["cleared_entries"] == 1
            assert cleared["freed_bytes"] > 0
            assert cache.get(111, "dialogs", "all") is None
        finally:
            cache.close()


class TestTelegramBrowserSWRAndClassification:
    @pytest.mark.asyncio
    async def test_swr_rehydrates_proxy_urls_across_port_token_rotation(self, in_memory_db, tmp_path):
        db_path = tmp_path / "browser_swr.db"
        state = SharedState()
        state.api_id = 424242
        cache = TelegramHistoryCache(db_path=db_path)
        streamer_v1 = _FakeStreamer(port=41001, token="tok_old")
        svc1 = TelegramBrowserService(
            state,
            main_db=in_memory_db.main_db,
            forward_db=in_memory_db.forward_db,
            video_streamer=streamer_v1,
            history_cache=cache,
        )

        msg_photo = SimpleNamespace(
            id=10,
            date=datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.timezone.utc),
            message="inline photo",
            media=SimpleNamespace(),
            photo=SimpleNamespace(),
            document=None,
            video=None,
            audio=None,
            voice=None,
            file=SimpleNamespace(name="pic.jpg", size=1234, mime_type="image/jpeg", width=800, height=600),
            sender_id=77,
            sender=SimpleNamespace(first_name="Alice", photo=SimpleNamespace()),
            out=False,
            noforwards=False,
        )
        dialog = SimpleNamespace(
            id=-100999,
            name="Media Room",
            entity=SimpleNamespace(title="Media Room", forum=True, photo=SimpleNamespace()),
            message=msg_photo,
            date=msg_photo.date,
            unread_count=0,
            pinned=False,
        )

        class _FakeClient:
            def iter_dialogs(self, **_kwargs):
                async def _gen():
                    yield dialog

                return _gen()

            def iter_messages(self, _chat_id, **_kwargs):
                async def _gen():
                    yield msg_photo

                return _gen()

            async def __call__(self, _req):
                return SimpleNamespace(topics=[SimpleNamespace(id=5, title="General", icon_color=0, closed=False)])

        try:
            live_d = await svc1.list_dialogs_page(_FakeClient(), limit=25)
            assert live_d["from_cache"] is False
            assert "41001" in live_d["dialogs"][0]["avatar_url"]

            live_t = await svc1.list_forum_topics_cached(_FakeClient(), -100999)
            assert live_t["from_cache"] is False
            assert live_t["topics"][0]["title"] == "General"

            live_m = await svc1.list_messages(_FakeClient(), -100999)
            assert live_m["from_cache"] is False
            assert "tok_old" in live_m["messages"][0]["thumb_url"]
            assert "tok_old" in live_m["messages"][0]["full_image_url"]
        finally:
            svc1.close()

        # Simulate restart with a new ephemeral loopback port and session token.
        cache2 = TelegramHistoryCache(db_path=db_path)
        streamer_v2 = _FakeStreamer(port=52002, token="tok_new")
        svc2 = TelegramBrowserService(
            state,
            main_db=in_memory_db.main_db,
            forward_db=in_memory_db.forward_db,
            video_streamer=streamer_v2,
            history_cache=cache2,
        )
        try:
            cached_d = svc2.get_cached_dialogs_page(limit=25)
            assert cached_d is not None and cached_d["from_cache"] is True
            assert "52002" in cached_d["dialogs"][0]["avatar_url"]
            assert "tok_new" in cached_d["dialogs"][0]["avatar_url"]

            cached_t = svc2.get_cached_forum_topics(-100999)
            assert cached_t is not None and cached_t["from_cache"] is True
            assert cached_t["topics"][0]["id"] == 5

            cached_m = svc2.get_cached_messages(-100999)
            assert cached_m is not None and cached_m["from_cache"] is True
            msg0 = cached_m["messages"][0]
            assert "52002" in msg0["thumb_url"] and "tok_new" in msg0["thumb_url"]
            assert "52002" in msg0["full_image_url"] and "tok_new" in msg0["full_image_url"]
            assert "52002" in msg0["sender_avatar_url"] and "tok_new" in msg0["sender_avatar_url"]
            assert "_has_thumb" not in msg0
        finally:
            svc2.close()

    @pytest.mark.asyncio
    async def test_image_document_classified_as_document_without_inline_preview(self, in_memory_db, tmp_path):
        state = SharedState()
        state.api_id = 555
        cache = TelegramHistoryCache(db_path=tmp_path / "cls.db")
        streamer = _FakeStreamer(port=45000, token="tok")
        svc = TelegramBrowserService(
            state,
            main_db=in_memory_db.main_db,
            forward_db=in_memory_db.forward_db,
            video_streamer=streamer,
            history_cache=cache,
        )
        now_dt = datetime.datetime(2026, 1, 1, 12, 0, tzinfo=datetime.timezone.utc)
        img_doc_msg = SimpleNamespace(
            id=201,
            date=now_dt,
            message="",
            media=SimpleNamespace(),
            photo=None,
            document=SimpleNamespace(thumbs=None, attributes=[]),
            video=None,
            audio=None,
            voice=None,
            file=SimpleNamespace(name="raw_photo.png", size=4096, mime_type="image/png"),
            out=False,
            noforwards=False,
        )
        inline_photo_msg = SimpleNamespace(
            id=202,
            date=now_dt,
            message="",
            media=SimpleNamespace(),
            photo=SimpleNamespace(),
            document=None,
            video=None,
            audio=None,
            voice=None,
            file=SimpleNamespace(name="inline.jpg", size=2048, mime_type="image/jpeg"),
            out=False,
            noforwards=False,
        )

        class _FakeClient:
            def iter_messages(self, _chat_id, **_kwargs):
                async def _gen():
                    yield img_doc_msg
                    yield inline_photo_msg

                return _gen()

        try:
            assert svc._classify_message_media(img_doc_msg) == "document"
            assert svc._classify_message_media(inline_photo_msg) == "photo"
            assert svc._has_visual_thumb(img_doc_msg, "document", "document") is False
            res = await svc.list_messages(_FakeClient(), -100111, force_refresh=True)
            by_id = {m["msg_id"]: m for m in res["messages"]}
            assert by_id[201]["media_type"] == "document"
            assert by_id[201]["media_subtype"] == "document"
            assert by_id[201]["thumb_url"] == ""
            assert by_id[201]["full_image_url"] == ""
            assert by_id[202]["media_type"] == "photo"
            assert by_id[202]["media_subtype"] == "photo"
            assert by_id[202]["full_image_url"] != ""
        finally:
            svc.close()

    @pytest.mark.asyncio
    async def test_offline_mixin_serves_cached_pages_before_connect(self):
        class _DummySvc(SystemIngestServiceMixin):
            pass

        svc = _DummySvc()
        svc._shared_state = SharedState()
        tg_browser = MagicMock()
        tg_browser.get_cached_dialogs_page.return_value = {
            "dialogs": [{"id": 1}],
            "from_cache": True,
            "cache_stale": False,
        }
        tg_browser.get_cached_forum_topics.return_value = {
            "topics": [{"id": 2}],
            "from_cache": True,
            "cache_stale": False,
        }
        tg_browser.get_cached_messages.return_value = {
            "messages": [{"msg_id": 3}],
            "from_cache": True,
            "cache_stale": False,
        }
        svc.ingest_service = SimpleNamespace(tg_browser_service=tg_browser)

        with patch("core_app.core.utils.ensure_client_connected", new=AsyncMock(return_value=None)) as mock_conn:
            res_d = await svc.list_tg_dialogs_page()
            res_t = await svc.list_tg_forum_topics(-1001)
            res_m = await svc.list_tg_messages(-1001)
            assert res_d["success"] is True and res_d["from_cache"] is True
            assert res_t["success"] is True and res_t["from_cache"] is True
            assert res_m["success"] is True and res_m["from_cache"] is True
            mock_conn.assert_not_awaited()

            # force_refresh bypasses cached shortcut and reports disconnected error.
            res_forced = await svc.list_tg_forum_topics(-1001, force_refresh=True)
            assert res_forced["success"] is False
            assert res_forced["error_code"] == ErrorCode.CLIENT_NOT_CONNECTED

    def test_diagnostics_reports_and_clears_tg_history_cache(self, tmp_path):
        cache = TelegramHistoryCache(db_path=tmp_path / "diag.db")
        cache.put(777, "dialogs", "all", {"dialogs": [{"id": 1, "title": "Hello"}]})
        tg_browser = MagicMock()
        tg_browser.history_cache = cache
        service = SimpleNamespace(
            _shared_state=SharedState(),
            _preview_cache=MagicMock(
                get_total_size=lambda: 100, clear_all=lambda: {"cleared_entries": 2, "freed_bytes": 100}
            ),
            thumb_manager=SimpleNamespace(db_path=None),
            vendor_manager=None,
            ingest_service=SimpleNamespace(tg_browser_service=tg_browser, get_ingest_tools_status=lambda: {}),
            buffer=None,
            _file_service=None,
            _has_unsynced_db_changes=lambda: False,
            _has_unsynced_share_db_changes=lambda: False,
            _has_unsynced_forward_db_changes=lambda: False,
            _invalidate_media_proxy_caches=MagicMock(),
        )
        try:
            diag = collect_system_diagnostics(service)
            assert diag["tg_history_cache_bytes"] > 0

            cleared = clear_service_preview_cache(service)
            assert cleared["success"] is True
            assert cleared["cleared_entries"] == 3
            assert cleared["freed_bytes"] > 100
            tg_browser.invalidate_cache.assert_called_once()
            assert cache.get(777, "dialogs", "all") is None
        finally:
            cache.close()
