"""Targeted unit tests closing remaining coverage gaps in VideoPlayerWidget, TDriveService, and TransferService."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt
from PySide6.QtGui import QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication

from core_app.application.transfer.transfer_service import TransferService
from core_app.core.errors import ErrorCode
from core_app.core.shared_state import SharedState
from core_app.infrastructure.local_fs import file_processor as fp
from core_app.presentation.native_ui.widgets import video_player_widget as vpw
from core_app.presentation.web_bridge.app_service import TDriveService


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_fake_vlc():
    state_ns = SimpleNamespace(Opening=1, Buffering=2, Playing=3, Paused=4, Stopped=5, Ended=6, Error=7)
    fake_player = MagicMock()
    fake_player.get_length.return_value = 120000
    fake_player.get_time.return_value = 30000
    fake_player.get_position.return_value = 0.25
    fake_player.get_state.return_value = state_ns.Playing
    fake_player.audio_get_track_description.return_value = [(-1, b"Disable"), (1, b"English")]
    fake_player.audio_get_track.return_value = 1
    fake_player.video_get_spu_description.return_value = [(-1, b"Disable"), (2, b"Sub")]
    fake_player.video_get_spu.return_value = -1

    fake_instance = MagicMock()
    fake_instance.media_new.return_value = MagicMock()
    fake_instance.media_player_new.return_value = fake_player

    fake_vlc = MagicMock()
    fake_vlc.State = state_ns
    fake_vlc.Instance.return_value = fake_instance
    return fake_vlc, fake_instance, fake_player


class TestVideoPlayerWidgetCoverage:
    def test_video_player_controls_keyboard_and_update_ui_states(self, qapp):
        fake_vlc, fake_inst, fake_player = _make_fake_vlc()
        with (
            patch.object(vpw, "_load_vlc_module", return_value=fake_vlc),
            patch.object(vpw.vlc_runtime, "get_shared_video_instance", return_value=fake_inst),
            patch.object(vpw.vlc_runtime, "is_shared_video_instance", return_value=True),
            patch("core_app.presentation.native_ui.widgets.video_player_widget.QToolTip.showText"),
        ):
            w = vpw.VideoPlayerWidget("http://127.0.0.1:9/stream/1", "demo.mp4", auto_start=False)
            try:
                w.resize(640, 480)
                w.show()
                QCoreApplication.processEvents()

                # Start playback & audio/volume controls
                w.start_playback()
                assert w.is_playing is True
                w.toggle_mute()
                assert w.is_muted is True
                w.toggle_mute()
                assert w.is_muted is False
                w.adjust_volume(-20)
                w.handle_volume_drag(0)
                assert w.is_muted is True
                w.handle_volume_drag(55)
                assert w.is_muted is False

                # Seek & format_time
                assert w.format_time(3661000) == "01:01:01"
                assert w.format_time(65000) == "01:05"
                w.handle_time_drag(500)
                w._commit_pending_seek()
                w._commit_pending_seek()  # no-op when None
                w.seek_relative(5000)
                assert w.get_slider_value_from_pos(50) >= 0

                # Event filter branches: mouse move, slider press, frame click, app deactivate, keys
                w.eventFilter(
                    w.position_slider,
                    QMouseEvent(
                        QEvent.Type.MouseButtonPress,
                        QPointF(20, 5),
                        QPointF(20, 5),
                        Qt.MouseButton.LeftButton,
                        Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier,
                    ),
                )
                w.eventFilter(
                    w.position_slider,
                    QMouseEvent(
                        QEvent.Type.MouseMove,
                        QPointF(25, 5),
                        QPointF(25, 5),
                        Qt.MouseButton.NoButton,
                        Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier,
                    ),
                )
                w.eventFilter(w.position_slider, QEvent(QEvent.Type.Leave))
                w.eventFilter(
                    w.volume_slider,
                    QMouseEvent(
                        QEvent.Type.MouseButtonPress,
                        QPointF(15, 5),
                        QPointF(15, 5),
                        Qt.MouseButton.LeftButton,
                        Qt.MouseButton.LeftButton,
                        Qt.KeyboardModifier.NoModifier,
                    ),
                )
                assert (
                    w.eventFilter(
                        w.video_frame,
                        QMouseEvent(
                            QEvent.Type.MouseButtonPress,
                            QPointF(10, 10),
                            QPointF(10, 10),
                            Qt.MouseButton.LeftButton,
                            Qt.MouseButton.LeftButton,
                            Qt.KeyboardModifier.NoModifier,
                        ),
                    )
                    is True
                )
                w.eventFilter(w, QEvent(QEvent.Type.ApplicationDeactivate))

                with patch.object(w, "isActiveWindow", return_value=True):
                    for key in (
                        Qt.Key.Key_Space,
                        Qt.Key.Key_Right,
                        Qt.Key.Key_Left,
                        Qt.Key.Key_M,
                        Qt.Key.Key_Up,
                        Qt.Key.Key_Down,
                    ):
                        ev = QKeyEvent(QEvent.Type.KeyPress, key, Qt.KeyboardModifier.NoModifier)
                        assert w.eventFilter(w, ev) is True

                # Controls hide/show & overlays
                w.sync_overlay_positions()
                w.hide_controls()
                w.show_controls()
                w.hide_overlays()

                # update_ui across Playing, Buffering, Stuck, Seeking, Ended, Error, Stopped
                w.is_playing = True
                w.set_position(200)
                w._volume_dirty = True
                fake_player.get_state.return_value = fake_vlc.State.Playing
                w.update_ui()
                w.last_time = 30000
                w.update_ui()
                w.update_ui()
                w.update_ui()  # triggers stuck_ticks > 2

                fake_player.get_state.return_value = fake_vlc.State.Buffering
                w.update_ui()

                fake_player.get_state.return_value = fake_vlc.State.Ended
                w.update_ui()
                assert w._has_ended is True
                w.play()  # replay resets ended flag

                fake_player.get_state.return_value = fake_vlc.State.Error
                w.update_ui()
                assert w._has_error is True
                w.play()  # replay resets error flag

                fake_player.get_state.return_value = fake_vlc.State.Stopped
                w.is_playing = True
                w.is_seeking = False
                w.update_ui()
                assert w.is_playing is False

                assert w.pause_for_background() is False
                w.play()
                assert w.pause_for_background() is True
                w.loading_overlay.spinner.rotate()
                w.loading_overlay.spinner.grab()
            finally:
                w.close_player()
                w.deleteLater()
                QCoreApplication.processEvents()


class TestTDriveServiceFacadeCoverage:
    @pytest.mark.asyncio
    async def test_service_delegation_methods(self):
        svc = object.__new__(TDriveService)
        svc._shared_state = MagicMock(
            is_logged_in=True,
            client=MagicMock(is_connected=MagicMock(return_value=True)),
            group_id=-1001,
            api_id=1,
            relay_channel_id=-1002,
            create_background_task=lambda c: c.close(),
        )
        svc._file_service = MagicMock(
            restore_items=AsyncMock(return_value={"success": True}),
            delete_items_permanently=AsyncMock(return_value={"success": True}),
            empty_trash=AsyncMock(return_value={"success": True}),
            get_trash_items=AsyncMock(return_value={"success": True}),
            move_items=AsyncMock(return_value={"success": True}),
        )
        svc._transfer_service = MagicMock(
            get_transfer_config=MagicMock(return_value={"chunkSize": 1}),
            watcher=MagicMock(get_all_statuses=MagicMock(return_value={})),
            upload_files=AsyncMock(return_value={"success": True}),
            upload_folder_recursive=AsyncMock(return_value={"success": True}),
            download_items=AsyncMock(return_value={"success": True}),
            cancel_transfer=MagicMock(return_value={"success": True}),
            pause_transfer=MagicMock(),
            resume_transfer=AsyncMock(return_value={"success": True}),
            get_incomplete_transfers=MagicMock(return_value={}),
            remove_transfer_history=MagicMock(return_value={"success": True}),
            remove_transfer_history_async=AsyncMock(return_value={"success": True}),
            reorder_queued_tasks=MagicMock(return_value={"success": True}),
        )
        svc._share_service = MagicMock(
            has_active_operations=MagicMock(return_value=True),
            create_share=AsyncMock(return_value={"success": True}),
            preview_share=AsyncMock(return_value={"success": True}),
            import_share=AsyncMock(return_value={"success": True}),
            get_shares=AsyncMock(return_value={"success": True}),
            delete_share=AsyncMock(return_value={"success": True}),
        )
        svc.metadata_manager = MagicMock(sync_db_to_cloud=AsyncMock(return_value=True))
        svc.share_metadata_manager = MagicMock(sync_db_to_cloud=AsyncMock(return_value=True))
        svc.forward_metadata_manager = MagicMock(sync_db_to_cloud=AsyncMock(return_value=True))
        svc._has_unsynced_forward_db_changes = MagicMock(return_value=True)
        svc._invalidate_media_proxy_caches = MagicMock()
        svc._create_progress_adapter = MagicMock(return_value=MagicMock())
        svc._schedule_background_task = MagicMock(side_effect=lambda c: c.close() if asyncio.iscoroutine(c) else None)
        svc.vendor_manager = MagicMock(
            get_all_statuses=MagicMock(return_value={}),
            ensure_component=AsyncMock(return_value={"success": True}),
            cancel_download=MagicMock(return_value=True),
        )
        svc.update_manager = MagicMock(
            check_for_updates=AsyncMock(return_value={"success": True}),
            download_update=AsyncMock(return_value={"success": True}),
            cancel_download=MagicMock(return_value=True),
            skip_version=MagicMock(return_value={"success": True}),
            validate_installer=MagicMock(return_value={"success": True, "installer_path": "setup.exe"}),
            launch_prepared_installer=MagicMock(return_value={"success": True}),
            launch_installer=MagicMock(return_value={"success": True}),
        )
        svc.audio_player = MagicMock(cleanup=MagicMock())
        svc.video_player = MagicMock(
            runner=None,
            start=AsyncMock(),
            get_tg_preview_url=MagicMock(return_value="http://127.0.0.1:9/tg_preview/1/2"),
        )
        svc.ingest_service = MagicMock(
            is_ingest_task=MagicMock(side_effect=lambda tid: tid.startswith("ingest_")),
            cancel_ingest_task=AsyncMock(return_value={"success": True}),
            pause_ingest_task=AsyncMock(return_value={"success": True}),
            resume_or_retry_ingest_task=AsyncMock(return_value={"success": True}),
            ytdlp_pipeline=MagicMock(),
            url_router=MagicMock(classify=MagicMock(return_value={"route": "web"})),
            parse_url=AsyncMock(return_value={"success": True}),
            enqueue_web_ingest=AsyncMock(return_value={"success": True}),
            enqueue_mse_mux_ingest=AsyncMock(return_value={"success": True}),
            enqueue_telegram_ingest=AsyncMock(return_value={"success": True}),
            get_ingest_tools_status=MagicMock(return_value={}),
            update_ytdlp=AsyncMock(return_value={"success": True}),
            ensure_ingest_tools=AsyncMock(return_value={"success": True}),
            get_ingest_task_log=MagicMock(return_value={"success": True}),
            recover_unfinished_ingests=AsyncMock(return_value={"success": True}),
            retry_failed_ingests=AsyncMock(return_value={"success": True}),
            tg_browser_service=MagicMock(
                list_dialogs=AsyncMock(return_value=[]),
                list_dialogs_page=AsyncMock(return_value={"dialogs": [], "next_offset_date": 0.0, "has_more": False}),
                list_forum_topics=AsyncMock(return_value=[]),
                list_forum_topics_cached=AsyncMock(
                    return_value={"topics": [], "from_cache": False, "cache_stale": False}
                ),
                list_messages=AsyncMock(return_value={"messages": []}),
                get_cached_dialogs_page=MagicMock(return_value=None),
                get_cached_forum_topics=MagicMock(return_value=None),
                get_cached_messages=MagicMock(return_value=None),
                resolve_tg_link=MagicMock(return_value={"chat_id": -1001}),
                resolve_tg_target=AsyncMock(return_value={"chat_id": -1001}),
                get_original_source_for_file=MagicMock(return_value={"src_msg_id": 5}),
            ),
        )

        # File & trash delegates
        assert (await svc.restore_items([]))["success"] is True
        assert (await svc.delete_items_permanently([{"type": "file", "id": 1}]))["success"] is True
        assert (await svc.empty_trash())["success"] is True
        assert (await svc.get_trash_items())["success"] is True
        assert (await svc.move_items([], 1))["success"] is True

        # Transfer delegates (both normal and ingest_ task IDs)
        assert svc.get_transfer_config() == {"chunkSize": 1}
        assert svc.get_all_file_statuses() == {}
        assert svc.upload_files(1, [], lambda *a: None)["success"] is True
        assert svc.upload_folder(1, "d", "t", lambda *a: None)["success"] is True
        assert svc.download_items([], "d", lambda *a: None)["success"] is True
        assert svc.cancel_transfer("normal_1")["success"] is True
        assert svc.cancel_transfer("ingest_1")["success"] is True
        assert svc.pause_transfer("normal_1", lambda *a: None)["success"] is True
        assert svc.pause_transfer("ingest_1", lambda *a: None)["success"] is True
        assert svc.resume_transfer("normal_1", lambda *a: None)["success"] is True
        assert svc.resume_transfer("ingest_1", lambda *a: None)["success"] is True
        assert svc.get_incomplete_transfers() == {}
        assert svc.remove_transfer_history("ingest_1")["success"] is True
        assert (await svc.remove_transfer_history_async("ingest_1"))["success"] is True
        assert svc.reorder_queued_tasks(["a"])["success"] is True

        # Share delegates
        assert svc.has_active_share_operations() is True
        assert (await svc.create_share([]))["success"] is True
        assert (await svc.preview_share("l"))["success"] is True
        assert (await svc.import_share("l"))["success"] is True
        assert (await svc.get_shares())["success"] is True
        assert (await svc.delete_share(1))["success"] is True

        # force_cloud_sync (success + exception + disconnected)
        sync_res = await svc.force_cloud_sync()
        assert sync_res == {"success": True, "synced_main": True, "synced_share": True, "synced_forward": True}
        svc.metadata_manager.sync_db_to_cloud = AsyncMock(side_effect=RuntimeError("sync err"))
        assert (await svc.force_cloud_sync())["error_code"] == ErrorCode.INTERNAL_ERROR
        svc._shared_state.is_logged_in = False
        assert (await svc.force_cloud_sync())["error_code"] == ErrorCode.CLIENT_NOT_CONNECTED

        # Components & updates
        assert svc.get_components_status()["success"] is True
        with patch("core_app.presentation.web_bridge.service_mixins.system_ingest_mixin.release_shared_video_instance"):
            assert (await svc.download_component("vlc", reinstall=True))["success"] is True
        assert svc.cancel_component_download("vlc")["cancelled"] is True
        assert (await svc.check_for_updates(True))["success"] is True
        assert (await svc.download_update())["success"] is True
        assert svc.cancel_update_download()["cancelled"] is True
        assert svc.skip_update_version("9.9.9")["success"] is True
        assert svc.prepare_update_install("setup.exe")["success"] is True
        assert svc.install_downloaded_update()["success"] is True

        # TG browser & ingest delegates (connected + disconnected)
        with patch(
            "core_app.presentation.web_bridge.service_mixins.system_ingest_mixin.utils.ensure_client_connected",
            AsyncMock(return_value=MagicMock()),
        ):
            assert (await svc.list_tg_dialogs("q"))["success"] is True
            page_res = await svc.list_tg_dialogs_page("q", limit=25, offset_date=123.5, force_refresh=True)
            assert page_res == {
                "success": True,
                "dialogs": [],
                "next_offset_date": 0.0,
                "has_more": False,
            }
            page_kwargs = svc.ingest_service.tg_browser_service.list_dialogs_page.call_args.kwargs
            assert page_kwargs == {
                "search_query": "q",
                "limit": 25,
                "offset_date": 123.5,
                "force_refresh": True,
            }
            assert (await svc.list_tg_forum_topics(-1001))["success"] is True
            assert (await svc.list_tg_messages(-1001))["success"] is True
            assert (await svc.list_tg_messages(-1001, force_refresh=True))["success"] is True
            msg_kwargs = svc.ingest_service.tg_browser_service.list_messages.call_args.kwargs
            assert msg_kwargs == {
                "chat_id": -1001,
                "topic_id": None,
                "offset_id": 0,
                "min_id": 0,
                "limit": 40,
                "media_filter": "all",
                "search_query": "",
                "around_msg_id": None,
                "unread_after_msg_id": None,
                "force_refresh": True,
            }
            assert (await svc.resolve_tg_target("https://t.me/x"))["chat_id"] == -1001
        with patch(
            "core_app.presentation.web_bridge.service_mixins.system_ingest_mixin.utils.ensure_client_connected",
            AsyncMock(return_value=None),
        ):
            assert (await svc.list_tg_dialogs("q"))["error_code"] == ErrorCode.CLIENT_NOT_CONNECTED
            page_down = await svc.list_tg_dialogs_page("q")
            assert page_down["success"] is False
            assert page_down["error_code"] == ErrorCode.CLIENT_NOT_CONNECTED
            assert page_down["dialogs"] == []
            assert page_down["has_more"] is False
            # Non-dict cache payloads must fall through to the disconnected check instead of unpacking.
            tg_browser = svc.ingest_service.tg_browser_service
            tg_browser.get_cached_dialogs_page.return_value = MagicMock()
            try:
                bad_cache_res = await svc.list_tg_dialogs_page("q")
                assert bad_cache_res["success"] is False
                assert bad_cache_res["error_code"] == ErrorCode.CLIENT_NOT_CONNECTED
            finally:
                tg_browser.get_cached_dialogs_page.return_value = None
            assert (await svc.list_tg_forum_topics(-1001))["error_code"] == ErrorCode.CLIENT_NOT_CONNECTED
            assert (await svc.list_tg_messages(-1001))["error_code"] == ErrorCode.CLIENT_NOT_CONNECTED
            assert svc.resolve_tg_link("https://t.me/x")["chat_id"] == -1001
            assert (await svc.resolve_tg_target("https://t.me/x"))["chat_id"] == -1001

        assert svc.get_original_tg_source(1)["src_msg_id"] == 5
        assert (await svc.prepare_tg_video_preview(-1001, 2, "T"))["success"] is True
        svc.video_player = None
        assert (await svc.prepare_tg_video_preview(-1001, 2))["error_code"] == ErrorCode.INTERNAL_ERROR

        assert svc.classify_ingest_url("u") == {"route": "web"}
        assert (await svc.parse_ingest_url("u"))["success"] is True
        assert (await svc.enqueue_web_ingest(url="u"))["success"] is True
        assert (await svc.enqueue_mse_mux_ingest(None))["success"] is True
        assert (await svc.enqueue_telegram_ingest([]))["success"] is True
        assert (await svc.cancel_ingest_task("t"))["success"] is True
        assert svc.get_ingest_tools_status() == {}
        assert (await svc.update_ytdlp_tool())["success"] is True
        assert (await svc.ensure_ingest_tools())["success"] is True
        assert svc.get_ingest_task_log("t")["success"] is True
        assert (await svc.recover_unfinished_ingests())["success"] is True
        assert (await svc.retry_failed_ingests())["success"] is True


class TestTransferServiceCoverage:
    @pytest.mark.asyncio
    async def test_cancel_pause_resume_and_remove_history_paths(self):
        loop = asyncio.get_running_loop()
        ss = SharedState()
        ss.loop = loop
        ss.active_tasks = {}
        ss.group_id = -1001
        ss.api_id = 1

        ts = object.__new__(TransferService)
        ts.shared_state = ss
        ts.db = MagicMock()
        ts.watcher = MagicMock()
        ts.controller = MagicMock()
        ts.uploader = MagicMock()
        ts.downloader = MagicMock()
        ts.metadata_manager = MagicMock(sync_db_to_cloud=AsyncMock())
        ts._active_sub_tasks = {}
        ts._cancelled_task_ids = set()
        ts.concurrency_limit = 3
        ts.sync_sleep_inhibition = MagicMock()

        # _compute_initial_resume_progress for single & folder tasks
        assert (
            TransferService._compute_initial_resume_progress(
                {"is_folder": False, "status": "completed", "total_size": 100}
            )
            == 100
        )
        assert (
            TransferService._compute_initial_resume_progress(
                {"is_folder": False, "status": "paused", "total_size": fp.CHUNK_SIZE * 2, "transferred_parts": [1]}
            )
            == fp.CHUNK_SIZE
        )
        assert (
            TransferService._compute_initial_resume_progress(
                {
                    "is_folder": True,
                    "total_size": fp.CHUNK_SIZE * 3,
                    "child_tasks": {
                        "c1": {"status": "completed", "total_size": 100},
                        "c2": {"status": "paused", "total_size": fp.CHUNK_SIZE, "transferred_parts": [1]},
                    },
                }
            )
            == 100 + fp.CHUNK_SIZE
        )

        # _build_resume_coroutines for folder upload & folder download
        ts.uploader._upload_single_file = AsyncMock()
        ts.downloader._download_single_item = AsyncMock()
        up_coros = ts._build_resume_coroutines(
            MagicMock(),
            "m1",
            {
                "type": "upload",
                "is_folder": True,
                "child_tasks": {
                    "done": {"status": "completed"},
                    "u2": {
                        "status": "paused",
                        "file_path": "a",
                        "parent_id": 1,
                        "file_hash": "h",
                        "total_size": 1,
                        "file_details": {},
                    },
                },
            },
            lambda *a, **k: None,
        )
        assert len(up_coros) == 1
        await up_coros[0]

        dl_coros = ts._build_resume_coroutines(
            MagicMock(),
            "m2",
            {
                "type": "download",
                "is_folder": True,
                "child_tasks": {
                    "d2": {"status": "paused", "save_path": "a", "file_details": {}, "transferred_parts": []},
                },
            },
            lambda *a, **k: None,
        )
        assert len(dl_coros) == 1
        await dl_coros[0]

        # cancel_sibling_sub_tasks cancels sibling only
        async def _sleep():
            await asyncio.sleep(5)

        t_excl = loop.create_task(_sleep())
        t_sib = loop.create_task(_sleep())
        ss.active_tasks = {"excl": t_excl, "sib": t_sib}
        ts._active_sub_tasks["main"] = {"excl", "sib"}
        assert ts.cancel_sibling_sub_tasks("main", exclude_sub_id="excl") == 1
        t_excl.cancel()
        await asyncio.gather(t_excl, t_sib, return_exceptions=True)

        # _cleanup_task_data upload & download & error
        ts.uploader.cleanup = AsyncMock()
        ts.downloader.cleanup = AsyncMock()
        await ts._cleanup_task_data({"type": "upload", "task_id": "1"})
        await ts._cleanup_task_data({"type": "download", "task_id": "2"})
        ts.uploader.cleanup = AsyncMock(side_effect=RuntimeError("clean err"))
        await ts._cleanup_task_data({"type": "upload", "task_id": "3"})

        # cancel_transfer & pause_transfer
        ts.controller.get_task.return_value = {"type": "upload", "task_id": "t9", "status": "paused"}
        ts.controller.get_created_artifacts.return_value = {}
        ts.controller.pause_all_sub_tasks = AsyncMock()
        assert ts.cancel_transfer("t9")["success"] is True

        # remove_transfer_history & remove_transfer_history_async error/ok
        ts.uploader.collect_unreferenced_orphan_msg_ids.return_value = [123]
        ts.uploader.delete_orphan_messages = AsyncMock(return_value=False)
        with patch(
            "core_app.application.transfer.transfer_service.utils.ensure_client_connected",
            AsyncMock(return_value=MagicMock()),
        ):
            assert (await ts.remove_transfer_history_async("t9"))["error_code"] == ErrorCode.TASK_FAILED
        ts.uploader.delete_orphan_messages = AsyncMock(return_value=True)
        with patch(
            "core_app.application.transfer.transfer_service.utils.ensure_client_connected",
            AsyncMock(return_value=MagicMock()),
        ):
            assert (await ts.remove_transfer_history_async("t9"))["success"] is True
        ts.remove_transfer_history("t9")

        # Drain any background tasks scheduled during cancel_transfer / pause_transfer
        pending = [tk for tk in list(ss.background_tasks) if not tk.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        assert ts._normalize_path("") == ""
        assert ts._normalize_path(r"\\?\C:\foo\bar")


class TestAppServicePreviewAudioAndFileFacades:
    @pytest.mark.asyncio
    async def test_audio_playlist_media_preview_and_file_facades(self):
        svc = object.__new__(TDriveService)
        svc._shared_state = MagicMock(
            is_logged_in=False,
            client=None,
            loop=asyncio.get_running_loop(),
        )
        svc._media = MagicMock(
            return_value=MagicMock(
                control_audio=MagicMock(return_value={"success": True}),
                preload_audio=AsyncMock(),
            )
        )
        svc.playlist_manager = MagicMock(
            get_playlists=MagicMock(return_value=[]),
            get_playlist_items=MagicMock(return_value={"success": True, "items": []}),
            create_playlist=MagicMock(return_value={"success": True}),
            rename_playlist=MagicMock(return_value={"success": True}),
            delete_playlist=MagicMock(return_value={"success": True}),
            add_items_to_playlist=MagicMock(return_value={"success": True}),
            remove_item_from_playlist=MagicMock(return_value={"success": True}),
            reorder_playlist_items=MagicMock(return_value={"success": True}),
        )
        svc._file_service = MagicMock(
            get_all_audio_files_sync=MagicMock(return_value={"success": True, "items": []}),
            get_thumbnails=AsyncMock(return_value={"success": True}),
            get_preview=AsyncMock(return_value={"success": True}),
            get_preview_file=AsyncMock(return_value={"success": True}),
            load_full_document=AsyncMock(return_value={"success": True}),
            get_preview_text=AsyncMock(return_value={"success": True}),
            get_text_page=AsyncMock(return_value={"success": True}),
            get_folder_tree_data=MagicMock(return_value=[{"id": 1}]),
            get_folder_contents=AsyncMock(return_value={"success": True}),
            get_folder_contents_recursive=AsyncMock(return_value={"success": True}),
            get_file_extended_details=AsyncMock(return_value={"success": True}),
            search_db_items=AsyncMock(),
            create_folder=AsyncMock(return_value={"success": True}),
            rename_item=AsyncMock(return_value={"success": True}),
            delete_items=AsyncMock(return_value={"success": True}),
            preview_service=MagicMock(
                prepare_folder_thumbnail_map_ids=AsyncMock(return_value={1: 10}),
                preload_image=AsyncMock(),
            ),
        )
        svc._auth_service = MagicMock(
            verify_api_credentials=AsyncMock(return_value={"success": True}),
            start_qr_login=AsyncMock(return_value={"success": True}),
            send_code_request=AsyncMock(return_value={"success": True}),
            detect_country_by_ip=AsyncMock(return_value={"success": True}),
            submit_verification_code=AsyncMock(return_value={"success": True}),
            submit_password=AsyncMock(return_value={"success": True}),
            get_user_info=AsyncMock(return_value={"success": True}),
            get_user_avatar=AsyncMock(return_value={"success": True}),
            reset_client_for_new_login_method=AsyncMock(return_value={"success": True}),
        )
        svc.vendor_manager = MagicMock(is_installed=MagicMock(return_value=False))
        svc._get_file_name_by_id = MagicMock(return_value="deck.pptx")
        svc.video_player = MagicMock(
            runner=None,
            port=None,
            start=AsyncMock(),
            get_server_info=MagicMock(return_value={"port": 5555}),
            get_thumb_url=MagicMock(return_value="http://127.0.0.1:5555/thumb/1"),
            get_doc_preview_url=MagicMock(return_value="http://127.0.0.1:5555/preview/doc/1"),
            cache_doc_bytes=MagicMock(),
            invalidate_doc_cache=MagicMock(),
            invalidate_file_info=MagicMock(),
        )

        # Audio & playlist delegates
        assert svc.control_audio("pause", 0)["success"] is True
        await svc.preload_audio(1)
        assert svc.get_all_audio_files()["success"] is True
        assert svc.get_playlists()["success"] is True
        assert svc.get_playlist_items("p")["success"] is True
        assert svc.create_playlist("p")["success"] is True
        assert svc.rename_playlist("p", "q")["success"] is True
        assert svc.delete_playlist("p")["success"] is True
        assert svc.add_to_playlist("p", [1])["success"] is True
        assert svc.remove_from_playlist("p", 1)["success"] is True
        assert svc.reorder_playlist_items("p", [1])["success"] is True

        # Local media server info & thumbnails (no port -> fallback; with port -> URLs)
        assert svc.get_media_server_info() == {"port": None, "token": None, "base_url": ""}
        assert (await svc.get_thumbnail_urls(1))["success"] is True
        svc.video_player.port = 5555
        assert svc.get_media_server_info() == {"port": 5555}
        assert (await svc.get_thumbnail_urls(1))["thumb_urls"] == {"1": "http://127.0.0.1:5555/thumb/1"}
        svc._file_service.preview_service.prepare_folder_thumbnail_map_ids = AsyncMock(side_effect=RuntimeError("err"))
        assert (await svc.get_thumbnail_urls(1)) == {"success": False, "thumb_urls": {}}
        await svc.preload_image(1)
        assert (await svc.get_thumbnails(1))["success"] is True
        assert (await svc.get_preview(1))["success"] is True

        # Office preview requires LibreOffice -> COMPONENT_MISSING
        assert (await svc.get_preview_file(1))["error_code"] == ErrorCode.COMPONENT_MISSING
        assert (await svc.load_full_document(1))["error_code"] == ErrorCode.COMPONENT_MISSING
        # PDF with active proxy uses DocumentPreviewer.get_preview_bytes
        svc._get_file_name_by_id.return_value = "doc.pdf"
        with patch(
            "core_app.application.preview.document.viewer.DocumentPreviewer.get_preview_bytes",
            AsyncMock(return_value=(b"%PDF", True, "doc.pdf")),
        ):
            assert "media_url" in await svc.get_preview_file(1)
            assert "media_url" in await svc.load_full_document(1)
        # Without proxy falls back to _file_service
        svc.video_player = None
        assert (await svc.get_preview_file(1))["success"] is True
        assert (await svc.load_full_document(1))["success"] is True
        assert (await svc.get_preview_text(1))["success"] is True
        assert (await svc.get_text_page(1, 0))["success"] is True

        # Auth & file delegates + cache invalidation
        assert (await svc.verify_api_credentials(1, "h"))["success"] is True
        assert (await svc.start_qr_login(lambda *a: None))["success"] is True
        assert (await svc.send_code_request("+1"))["success"] is True
        assert (await svc.detect_country_by_ip())["success"] is True
        assert (await svc.submit_verification_code("123"))["success"] is True
        assert (await svc.submit_password("pw"))["success"] is True
        assert (await svc.get_user_info())["success"] is True
        assert (await svc.get_user_avatar())["success"] is True
        assert (await svc.reset_client_for_new_login_method())["success"] is True
        assert svc.get_folder_tree_data() == [{"id": 1}]
        assert (await svc.get_folder_contents(1))["success"] is True
        assert (await svc.get_folder_contents_recursive(1))["success"] is True
        assert (await svc.get_file_extended_details(1))["success"] is True
        await svc.search_db_items(1, "q", lambda *a: None, "r1")
        assert (await svc.create_folder(1, "n"))["success"] is True
        svc.video_player = MagicMock(invalidate_doc_cache=MagicMock(), invalidate_file_info=MagicMock())
        assert (await svc.rename_item(1, "n", "file"))["success"] is True
        assert (await svc.delete_items([{"type": "file", "id": 1}]))["success"] is True
        svc._invalidate_media_proxy_caches(None)
        svc.video_player.invalidate_doc_cache.assert_any_call()


class TestPowerManagerAndSharedState:
    def test_power_manager_set_thread_execution_state_and_owner_thread(self):
        from core_app.application.system import power_manager as pm

        with patch.object(pm, "_set_thread_execution_state", return_value=True):
            inh = pm.SleepInhibitor(enabled=True)
            assert inh.enabled is True
            assert inh.update(True) is True
            assert inh.update(True) is True  # unchanged no-op
            assert inh.set_enabled(False, is_active=True) is False
            inh._inhibited = True
            assert inh.release() is False
            inh._queue.put((None, [], MagicMock()))
            if inh._thread is not None:
                inh._thread.join(timeout=2)

    @pytest.mark.asyncio
    async def test_shared_state_helpers_and_cross_thread_scheduling(self):
        loop = asyncio.get_running_loop()
        ss = SharedState(loop=loop)
        ss.group_id = -100123
        assert ss.get_active_upload_target() == (1, -100123)
        assert ss._background_tasks is ss.background_tasks

        async def _noop():
            return 1

        # Closed loop closes coroutine cleanly
        closed_loop = asyncio.new_event_loop()
        closed_loop.close()
        ss_closed = SharedState(loop=closed_loop)
        assert ss_closed.create_background_task(_noop()) is None

        # Cross-thread scheduling path
        import threading

        scheduled = []

        def _spawn():
            ss.create_background_task(_noop())
            scheduled.append(True)

        th = threading.Thread(target=_spawn)
        th.start()
        th.join(timeout=2)
        assert scheduled == [True]
        await asyncio.sleep(0.05)


class TestVideoStreamerEdgePaths:
    @pytest.mark.asyncio
    async def test_video_streamer_handlers_auth_errors_and_tg_routes(self):
        from aiohttp.test_utils import make_mocked_request
        from core_app.application.preview.video.player import VideoStreamer

        buf = MagicMock()
        buf.shared_state = MagicMock(client=MagicMock(is_connected=MagicMock(return_value=True)))
        streamer = VideoStreamer(buf, db_handler=MagicMock())
        streamer.session_token = "tok_ok"

        # _detect_image_mime all formats
        assert VideoStreamer._detect_image_mime(b"\x89PNG\r\n\x1a\n...") == "image/png"
        assert VideoStreamer._detect_image_mime(b"GIF89a...") == "image/gif"
        assert VideoStreamer._detect_image_mime(b"RIFF\x00\x00\x00\x00WEBP") == "image/webp"
        assert VideoStreamer._detect_image_mime(b"BM...") == "image/bmp"
        assert VideoStreamer._detect_image_mime(b"\xff\xd8\xff") == "image/jpeg"

        # Forbidden token checks
        bad_req = make_mocked_request("GET", "/thumb/1?token=wrong", match_info={"file_id": "1"})
        assert (await streamer.handle_thumb(bad_req)).status == 403
        bad_img = make_mocked_request("GET", "/preview/image/1?token=wrong", match_info={"map_id": "1"})
        assert (await streamer.handle_preview_image(bad_img)).status == 403
        bad_doc = make_mocked_request("GET", "/preview/doc/1?token=wrong", match_info={"map_id": "1"})
        assert (await streamer.handle_preview_document(bad_doc)).status == 403
        bad_tg_t = make_mocked_request("GET", "/tg_thumb/1/2?token=wrong", match_info={"chat_id": "1", "msg_id": "2"})
        assert (await streamer.handle_tg_thumb(bad_tg_t)).status == 403
        bad_tg_p = make_mocked_request("GET", "/tg_preview/1/2?token=wrong", match_info={"chat_id": "1", "msg_id": "2"})
        assert (await streamer.handle_tg_preview(bad_tg_p)).status == 403

        # Unavailable services -> 503
        ok_req_thumb = make_mocked_request("GET", "/thumb/1?token=tok_ok", match_info={"file_id": "1"})
        assert (await streamer.handle_thumb(ok_req_thumb)).status == 503
        ok_req_img = make_mocked_request("GET", "/preview/image/1?token=tok_ok", match_info={"map_id": "1"})
        assert (await streamer.handle_preview_image(ok_req_img)).status == 503
        ok_req_doc = make_mocked_request("GET", "/preview/doc/1?token=tok_ok", match_info={"map_id": "1"})
        assert (await streamer.handle_preview_document(ok_req_doc)).status == 503
        assert (await streamer.handle_preview_document_options(ok_req_doc)).status == 204

        # Valid service: thumb 200/404 + ETag revalidation, image 200/404, doc 200/206/416
        thumb_bytes = b"\xff\xd8jpg"
        thumb_get = MagicMock(side_effect=[thumb_bytes, None])
        streamer._file_service = MagicMock(
            thumb_manager=MagicMock(get_thumbnail_bytes=thumb_get),
            preview_service=MagicMock(get_preview_bytes=AsyncMock(side_effect=[b"\x89PNG\r\n\x1a\nx", None])),
        )
        with patch.object(streamer, "_get_file_info", AsyncMock(return_value={"content_id": 1})):
            first_thumb_resp = await streamer.handle_thumb(ok_req_thumb)
            assert first_thumb_resp.status == 200
            assert first_thumb_resp.body == thumb_bytes
            assert first_thumb_resp.headers["Cache-Control"] == "private, no-cache"
            assert first_thumb_resp.headers["Access-Control-Allow-Origin"] == "*"
            etag = first_thumb_resp.headers["ETag"]
            assert etag.startswith('"') and etag.endswith('"') and len(etag) > 2
            assert (await streamer.handle_thumb(ok_req_thumb)).status == 404

            thumb_get.side_effect = None
            thumb_get.return_value = thumb_bytes
            exact_req = make_mocked_request(
                "GET",
                "/thumb/1?token=tok_ok",
                match_info={"file_id": "1"},
                headers={"If-None-Match": etag},
            )
            exact_resp = await streamer.handle_thumb(exact_req)
            assert exact_resp.status == 304
            assert exact_resp.headers["ETag"] == etag
            wildcard_req = make_mocked_request(
                "GET",
                "/thumb/1?token=tok_ok",
                match_info={"file_id": "1"},
                headers={"If-None-Match": "*"},
            )
            assert (await streamer.handle_thumb(wildcard_req)).status == 304
            multi_req = make_mocked_request(
                "GET",
                "/thumb/1?token=tok_ok",
                match_info={"file_id": "1"},
                headers={"If-None-Match": f'"other", {etag}'},
            )
            assert (await streamer.handle_thumb(multi_req)).status == 304
            stale_req = make_mocked_request(
                "GET",
                "/thumb/1?token=tok_ok",
                match_info={"file_id": "1"},
                headers={"If-None-Match": '"stale"'},
            )
            stale_resp = await streamer.handle_thumb(stale_req)
            assert stale_resp.status == 200
            assert stale_resp.body == thumb_bytes
            assert stale_resp.headers["ETag"] == etag
        assert (await streamer.handle_preview_image(ok_req_img)).status == 200
        assert (await streamer.handle_preview_image(ok_req_img)).status == 404

        streamer.cache_doc_bytes(1, False, b"0123456789")
        assert (await streamer.handle_preview_document(ok_req_doc)).status == 200
        rng_req = make_mocked_request(
            "GET", "/preview/doc/1?token=tok_ok", match_info={"map_id": "1"}, headers={"Range": "bytes=0-3"}
        )
        assert (await streamer.handle_preview_document(rng_req)).status == 206
        bad_rng = make_mocked_request(
            "GET", "/preview/doc/1?token=tok_ok", match_info={"map_id": "1"}, headers={"Range": "bytes=99-100"}
        )
        assert (await streamer.handle_preview_document(bad_rng)).status == 416

        # TG thumb cache hit, miss, invalid ID, offline client, 404
        bad_id_req = make_mocked_request(
            "GET", "/tg_thumb/abc/2?token=tok_ok", match_info={"chat_id": "abc", "msg_id": "2"}
        )
        assert (await streamer.handle_tg_thumb(bad_id_req)).status == 400
        tg_t_req = make_mocked_request("GET", "/tg_thumb/1/2?token=tok_ok", match_info={"chat_id": "1", "msg_id": "2"})
        streamer._put_cached_tg_thumb(1, 2, b"\xff\xd8thumb")
        assert (await streamer.handle_tg_thumb(tg_t_req)).status == 200
        streamer._tg_thumb_cache.clear()
        streamer._tg_thumb_cache_bytes = 0
        buf.shared_state.client.get_messages = AsyncMock(return_value=None)
        assert (await streamer.handle_tg_thumb(tg_t_req)).status == 404
        buf.shared_state.client.is_connected.return_value = False
        assert (await streamer.handle_tg_thumb(tg_t_req)).status == 503
        tg_p_req = make_mocked_request(
            "GET", "/tg_preview/1/2?token=tok_ok", match_info={"chat_id": "1", "msg_id": "2"}
        )
        assert (await streamer.handle_tg_preview(tg_p_req)).status == 503

        # _extract_tg_media_info document fallback & tg_preview 404/0-size/416
        msg_doc = SimpleNamespace(file=None, document=SimpleNamespace(size=1024, mime_type="video/mp4"))
        assert VideoStreamer._extract_tg_media_info(msg_doc) == (1024, "video/mp4")
        buf.shared_state.client.is_connected.return_value = True
        buf.shared_state.client.get_messages = AsyncMock(return_value=None)
        assert (await streamer.handle_tg_preview(tg_p_req)).status == 404
        zero_msg = SimpleNamespace(media=object(), file=SimpleNamespace(size=0, mime_type="video/mp4", name="z.mp4"))
        buf.shared_state.client.get_messages = AsyncMock(return_value=zero_msg)
        assert (await streamer.handle_tg_preview(tg_p_req)).status == 200
        zero_rng = make_mocked_request(
            "GET",
            "/tg_preview/1/2?token=tok_ok",
            match_info={"chat_id": "1", "msg_id": "2"},
            headers={"Range": "bytes=0-1"},
        )
        assert (await streamer.handle_tg_preview(zero_rng)).status == 416

    @pytest.mark.asyncio
    async def test_video_streamer_tg_avatar_and_full_thumb_cache(self):
        from aiohttp.test_utils import make_mocked_request
        from core_app.application.preview.video.player import VideoStreamer

        client = MagicMock()
        client.is_connected = MagicMock(return_value=True)
        buf = MagicMock()
        buf.shared_state = MagicMock(client=client)
        streamer = VideoStreamer(buf, db_handler=MagicMock())
        streamer.session_token = "tok_ok"

        # Bad token and malformed /tg_avatar/ entity IDs are rejected up front.
        bad_avatar = make_mocked_request("GET", "/tg_avatar/1?token=bad", match_info={"entity_id": "1"})
        assert (await streamer.handle_tg_avatar(bad_avatar)).status == 403
        bad_entity = make_mocked_request("GET", "/tg_avatar/abc?token=tok_ok", match_info={"entity_id": "abc"})
        assert (await streamer.handle_tg_avatar(bad_entity)).status == 400

        # Disconnected client yields 503 until connectivity is restored.
        client.is_connected.return_value = False
        offline_req = make_mocked_request("GET", "/tg_avatar/-1001?token=tok_ok", match_info={"entity_id": "-1001"})
        assert (await streamer.handle_tg_avatar(offline_req)).status == 503
        client.is_connected.return_value = True

        # Cache hit serves bytes without touching Telethon RPCs.
        client.download_profile_photo = AsyncMock(return_value=b"\x89PNG\r\n\x1a\navatar")
        streamer._put_cached_tg_avatar(-1001, b"\xff\xd8\xff\xe0cached")
        cache_req = make_mocked_request("GET", "/tg_avatar/-1001?token=tok_ok", match_info={"entity_id": "-1001"})
        cached_resp = await streamer.handle_tg_avatar(cache_req)
        assert cached_resp.status == 200
        assert cached_resp.body == b"\xff\xd8\xff\xe0cached"
        assert cached_resp.content_type == "image/jpeg"
        client.download_profile_photo.assert_not_awaited()

        # Fresh download is cached and returned with detected MIME type.
        live_req = make_mocked_request("GET", "/tg_avatar/-1002?token=tok_ok", match_info={"entity_id": "-1002"})
        live_resp = await streamer.handle_tg_avatar(live_req)
        assert live_resp.status == 200
        assert live_resp.body == b"\x89PNG\r\n\x1a\navatar"
        assert live_resp.content_type == "image/png"
        client.download_profile_photo.assert_awaited_once_with(-1002, file=bytes, download_big=False)
        assert streamer._get_cached_tg_avatar(-1002) == (True, b"\x89PNG\r\n\x1a\navatar")

        # Missing avatar returns 404 and negative-caches to suppress duplicate RPCs.
        client.download_profile_photo = AsyncMock(return_value=None)
        missing_req = make_mocked_request("GET", "/tg_avatar/-1003?token=tok_ok", match_info={"entity_id": "-1003"})
        assert (await streamer.handle_tg_avatar(missing_req)).status == 404
        assert (await streamer.handle_tg_avatar(missing_req)).status == 404
        assert client.download_profile_photo.await_count == 1
        assert streamer._get_cached_tg_avatar(-1003) == (True, None)

        # Avatar download exceptions (e.g. invalid peer) also return 404 and negative-cache.
        client.download_profile_photo = AsyncMock(side_effect=ValueError("invalid peer"))
        error_req = make_mocked_request("GET", "/tg_avatar/-1004?token=tok_ok", match_info={"entity_id": "-1004"})
        assert (await streamer.handle_tg_avatar(error_req)).status == 404
        assert (await streamer.handle_tg_avatar(error_req)).status == 404
        assert client.download_profile_photo.await_count == 1
        assert streamer._get_cached_tg_avatar(-1004) == (True, None)

        # ?full=1 downloads full media and caches independently from the thumbnail.
        msg = SimpleNamespace(id=55, photo=object())
        client.get_messages = AsyncMock(return_value=msg)
        client.download_media = AsyncMock(side_effect=[b"\xff\xd8thumb", b"\x89PNG\r\n\x1a\nfull"])
        thumb_req = make_mocked_request(
            "GET", "/tg_thumb/1/55?token=tok_ok", match_info={"chat_id": "1", "msg_id": "55"}
        )
        full_req = make_mocked_request(
            "GET",
            "/tg_thumb/1/55?token=tok_ok&full=1",
            match_info={"chat_id": "1", "msg_id": "55"},
        )
        assert (await streamer.handle_tg_thumb(thumb_req)).status == 200
        assert (await streamer.handle_tg_thumb(full_req)).status == 200
        calls = client.download_media.await_args_list
        assert calls[0].args == (msg,)
        assert calls[0].kwargs == {"thumb": -1, "file": bytes}
        assert calls[1].args == (msg,)
        assert calls[1].kwargs == {"file": bytes}
        assert streamer._get_cached_tg_thumb(1, 55) == b"\xff\xd8thumb"
        assert streamer._get_cached_tg_thumb(1, 55, full=True) == b"\x89PNG\r\n\x1a\nfull"
        # Cached full response does not trigger another RPC.
        assert (await streamer.handle_tg_thumb(full_req)).status == 200
        assert client.download_media.await_count == 2


class TestForwardMetadataManagerCoverage:
    @pytest.mark.asyncio
    async def test_forward_metadata_manager_init_restore_and_background_sync(self, in_memory_db):
        import gzip
        from core_app.core import crypto_handler as cr
        from core_app.infrastructure.telegram.forward_metadata_manager import (
            FORWARD_SNAPSHOT_TAG,
            ForwardMetadataManager,
        )

        fwd_db = in_memory_db["forward_db"]
        ss = SharedState(loop=asyncio.get_running_loop())
        ss.api_id = 12345
        ss.group_id = -1001
        ss.is_logged_in = False
        ss.client = None

        mgr = ForwardMetadataManager(fwd_db, ss)
        assert await mgr._trigger_background_sync() is None

        # Locked coalescing branch
        ss.is_logged_in = True
        ss.client = MagicMock()
        async with mgr._lock:
            assert await mgr._trigger_background_sync() is None
            assert mgr._sync_pending is True

        # Background sync ok & false branches
        with patch.object(mgr, "sync_db_to_cloud", AsyncMock(return_value=True)):
            assert await mgr._trigger_background_sync() is True
        with patch.object(mgr, "sync_db_to_cloud", AsyncMock(return_value=False)):
            assert await mgr._trigger_background_sync() is False
        with patch.object(mgr, "sync_db_to_cloud", AsyncMock(side_effect=RuntimeError("boom"))):
            assert await mgr._trigger_background_sync() is False

        # _collect_group_ids list/int dedup
        assert mgr._collect_group_ids([-1001, -1002, -1002]) == [-1001, -1002]

        # _find_snapshot_in_group list & get_messages fallback
        msg_hit = SimpleNamespace(id=77, text=f"snap {FORWARD_SNAPSHOT_TAG}", date=100.0)
        client = MagicMock()
        client.iter_messages = MagicMock(return_value=[msg_hit])
        found_msg, found_gid = await mgr._find_latest_snapshot_message(client, [-1001])
        assert found_msg is msg_hit and found_gid == -1001

        client.iter_messages = MagicMock(side_effect=RuntimeError("iter err"))
        client.get_messages = AsyncMock(return_value=[msg_hit])
        assert await mgr._find_snapshot_in_group(client, -1001) is msg_hit

        # _restore_db_from_snapshot empty bytes -> False; SQL dump -> True; invalid decrypt -> False
        empty_msg = SimpleNamespace(id=1, download_media=AsyncMock(return_value=b""))
        assert await mgr._restore_db_from_snapshot(empty_msg, -1001, 12345, fwd_db._get_conn()) is False

        bad_msg = SimpleNamespace(id=2, download_media=AsyncMock(return_value=b"not-valid-cipher"))
        assert await mgr._restore_db_from_snapshot(bad_msg, -1001, 12345, fwd_db._get_conn()) is False

        key = cr.generate_key_from_api_id("12345")
        sql_dump = "INSERT INTO forward_channels (channel_index, telegram_channel_id, channel_title, created_at, msg_count, is_active) VALUES (1, -10099, 'FV', '2026-01-01', 0, 1);\n"
        enc = cr.encrypt(gzip.compress(sql_dump.encode("utf-8")), key)
        good_msg = SimpleNamespace(id=3, download_media=AsyncMock(return_value=enc))
        assert await mgr._restore_db_from_snapshot(good_msg, -1001, 12345, fwd_db._get_conn()) is True
        assert mgr._last_snapshot_msg_id == 3
        mgr.reset_state()
        assert mgr._last_snapshot_msg_id is None


class TestTgProxyGuardsAndCancellation:
    @staticmethod
    def _make_streamer():
        from core_app.application.preview.video.player import VideoStreamer

        client = MagicMock()
        client.is_connected = MagicMock(return_value=True)
        buf = MagicMock()
        buf.shared_state = MagicMock(client=client)
        streamer = VideoStreamer(buf, db_handler=MagicMock())
        streamer.session_token = "tok_ok"
        return streamer, client

    @pytest.mark.asyncio
    async def test_handle_tg_thumb_negative_caches_404_responses(self):
        from aiohttp.test_utils import make_mocked_request

        streamer, client = self._make_streamer()
        client.get_messages = AsyncMock(return_value=None)
        req = make_mocked_request("GET", "/tg_thumb/1/77?token=tok_ok", match_info={"chat_id": "1", "msg_id": "77"})

        first = await streamer.handle_tg_thumb(req)
        second = await streamer.handle_tg_thumb(req)

        assert first.status == 404
        assert second.status == 404
        assert client.get_messages.await_count == 1
        assert streamer._is_tg_thumb_neg_cached(1, 77, full=False) is True

    @pytest.mark.asyncio
    async def test_handle_tg_thumb_timeout_returns_504_without_negative_cache(self):
        from aiohttp.test_utils import make_mocked_request

        streamer, client = self._make_streamer()
        streamer._TG_THUMB_TIMEOUT_SEC = 0.02
        client.get_messages = AsyncMock(return_value=SimpleNamespace(id=99, photo=object()))

        async def slow_download(*args, **kwargs):
            await asyncio.sleep(10)

        client.download_media = AsyncMock(side_effect=slow_download)
        req = make_mocked_request("GET", "/tg_thumb/1/99?token=tok_ok", match_info={"chat_id": "1", "msg_id": "99"})

        assert (await streamer.handle_tg_thumb(req)).status == 504
        assert (await streamer.handle_tg_thumb(req)).status == 504
        assert client.download_media.await_count == 2
        assert streamer._is_tg_thumb_neg_cached(1, 99, full=False) is False

    @pytest.mark.asyncio
    async def test_handle_tg_thumb_closing_transport_returns_499_before_rpc(self):
        from aiohttp.test_utils import make_mocked_request

        streamer, client = self._make_streamer()
        client.get_messages = AsyncMock()
        transport = MagicMock()
        transport.is_closing.return_value = True
        req = make_mocked_request(
            "GET",
            "/tg_thumb/1/5?token=tok_ok",
            match_info={"chat_id": "1", "msg_id": "5"},
            transport=transport,
        )

        resp = await streamer.handle_tg_thumb(req)

        assert resp.status == 499
        client.get_messages.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_handle_tg_thumb_and_avatar_closing_returns_503(self):
        from aiohttp.test_utils import make_mocked_request

        streamer, client = self._make_streamer()
        client.get_messages = AsyncMock()
        client.download_profile_photo = AsyncMock()
        streamer._closing = True
        thumb_req = make_mocked_request("GET", "/tg_thumb/1/6?token=tok_ok", match_info={"chat_id": "1", "msg_id": "6"})
        avatar_req = make_mocked_request("GET", "/tg_avatar/-1006?token=tok_ok", match_info={"entity_id": "-1006"})

        thumb_resp = await streamer.handle_tg_thumb(thumb_req)
        avatar_resp = await streamer.handle_tg_avatar(avatar_req)

        assert thumb_resp.status == 503
        assert avatar_resp.status == 503
        client.get_messages.assert_not_awaited()
        client.download_profile_photo.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_handle_tg_thumb_deduplicates_concurrent_misses(self):
        from aiohttp.test_utils import make_mocked_request

        streamer, client = self._make_streamer()
        started = asyncio.Event()
        release = asyncio.Event()
        msg = SimpleNamespace(id=88, photo=object())
        client.get_messages = AsyncMock(return_value=msg)

        async def slow_download(*args, **kwargs):
            started.set()
            await release.wait()
            return b"\xff\xd8shared-thumb"

        client.download_media = AsyncMock(side_effect=slow_download)
        req = make_mocked_request("GET", "/tg_thumb/1/88?token=tok_ok", match_info={"chat_id": "1", "msg_id": "88"})

        first_task = asyncio.create_task(streamer.handle_tg_thumb(req))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        second_task = asyncio.create_task(streamer.handle_tg_thumb(req))
        await asyncio.sleep(0.02)
        release.set()
        first_resp, second_resp = await asyncio.gather(first_task, second_task)

        assert first_resp.status == 200
        assert second_resp.status == 200
        assert first_resp.body == second_resp.body == b"\xff\xd8shared-thumb"
        assert client.get_messages.await_count == 1
        assert client.download_media.await_count == 1

    @pytest.mark.asyncio
    async def test_handle_tg_avatar_deduplicates_concurrent_misses(self):
        from aiohttp.test_utils import make_mocked_request

        streamer, client = self._make_streamer()
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_avatar(*args, **kwargs):
            started.set()
            await release.wait()
            return b"\x89PNG\r\n\x1a\nshared-avatar"

        client.download_profile_photo = AsyncMock(side_effect=slow_avatar)
        req = make_mocked_request("GET", "/tg_avatar/-1009?token=tok_ok", match_info={"entity_id": "-1009"})

        first_task = asyncio.create_task(streamer.handle_tg_avatar(req))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        second_task = asyncio.create_task(streamer.handle_tg_avatar(req))
        await asyncio.sleep(0.02)
        release.set()
        first_resp, second_resp = await asyncio.gather(first_task, second_task)

        assert first_resp.status == 200
        assert second_resp.status == 200
        assert first_resp.body == second_resp.body == b"\x89PNG\r\n\x1a\nshared-avatar"
        assert client.download_profile_photo.await_count == 1
        assert streamer._get_cached_tg_avatar(-1009) == (
            True,
            b"\x89PNG\r\n\x1a\nshared-avatar",
        )

    @pytest.mark.asyncio
    async def test_handle_tg_avatar_timeout_returns_504_without_cache(self):
        from aiohttp.test_utils import make_mocked_request

        streamer, client = self._make_streamer()
        streamer._TG_AVATAR_TIMEOUT_SEC = 0.02

        async def slow_avatar(*args, **kwargs):
            await asyncio.sleep(10)

        client.download_profile_photo = AsyncMock(side_effect=slow_avatar)
        req = make_mocked_request("GET", "/tg_avatar/-2001?token=tok_ok", match_info={"entity_id": "-2001"})

        assert (await streamer.handle_tg_avatar(req)).status == 504
        assert (await streamer.handle_tg_avatar(req)).status == 504
        assert client.download_profile_photo.await_count == 2
        assert streamer._get_cached_tg_avatar(-2001) == (False, None)

    @pytest.mark.asyncio
    async def test_handle_tg_avatar_closing_transport_returns_499_before_rpc(self):
        from aiohttp.test_utils import make_mocked_request

        streamer, client = self._make_streamer()
        client.download_profile_photo = AsyncMock()
        transport = MagicMock()
        transport.is_closing.return_value = True
        req = make_mocked_request(
            "GET",
            "/tg_avatar/-1005?token=tok_ok",
            match_info={"entity_id": "-1005"},
            transport=transport,
        )

        resp = await streamer.handle_tg_avatar(req)

        assert resp.status == 499
        client.download_profile_photo.assert_not_awaited()

    def test_media_playback_coordinator_stop_video_calls_cancel_streams(self):
        from core_app.presentation.web_bridge.media_playback_coordinator import MediaPlaybackCoordinator

        svc = SimpleNamespace(
            _video_prewarm_task=None,
            _active_video_content_id=123,
            _active_audio_content_id=None,
            buffer=MagicMock(),
            video_player=MagicMock(),
        )

        MediaPlaybackCoordinator(svc).stop_video_stream()

        svc.video_player.cancel_streams.assert_called_once_with(123)
        svc.buffer.cancel_readaheads.assert_called_once_with(123)

    def test_media_playback_coordinator_stop_audio_calls_cancel_streams(self):
        from core_app.presentation.web_bridge.media_playback_coordinator import MediaPlaybackCoordinator

        svc = SimpleNamespace(
            _audio_prewarm_task=None,
            _active_audio_content_id=456,
            _active_video_content_id=None,
            buffer=MagicMock(),
            video_player=MagicMock(),
        )

        MediaPlaybackCoordinator(svc).stop_audio_stream()

        svc.video_player.cancel_streams.assert_called_once_with(456)
        svc.buffer.cancel_readaheads.assert_called_once_with(456)
