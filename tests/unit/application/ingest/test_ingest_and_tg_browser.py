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
