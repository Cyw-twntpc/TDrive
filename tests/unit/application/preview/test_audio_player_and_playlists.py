"""Unit tests for cloud audio indexing, local playlist persistence, and VLC audio control."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.application.preview.audio.playlist_manager import PlaylistManager
from core_app.application.preview.audio.player import AudioPlayerManager


def _seed_audio_library(main_db):
    """Populate in_memory_db with nested folders, active audio files, non-audio files, and trashed items."""
    folder_repo = FolderRepository(main_db)
    file_repo = FileRepository(main_db)
    trash_repo = TrashRepository(main_db)

    conn = main_db._get_conn()
    cur = conn.cursor()
    cur.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
    root_id = cur.fetchone()["id"]

    music_folder_id = folder_repo.add_folder(root_id, "Music")
    sub_folder_id = folder_repo.add_folder(music_folder_id, "Jazz")
    trashed_folder_id = folder_repo.add_folder(root_id, "OldTracks")

    _, song1_map = file_repo.add_file(root_id, "intro.mp3", time.time(), file_hash="hash_intro", size=2048)
    _, song2_map = file_repo.add_file(music_folder_id, "night.flac", time.time(), file_hash="hash_night", size=1048576)
    _, song3_map = file_repo.add_file(sub_folder_id, "blues.wav", time.time(), file_hash="hash_blues", size=524288)
    _, non_audio_map = file_repo.add_file(music_folder_id, "cover.png", time.time(), file_hash="hash_cover", size=4096)
    _, trashed_song_map = file_repo.add_file(
        music_folder_id, "deleted.ogg", time.time(), file_hash="hash_deleted", size=1024
    )
    _, folder_trashed_song_map = file_repo.add_file(
        trashed_folder_id, "hidden.m4a", time.time(), file_hash="hash_hidden", size=1024
    )

    trash_repo.soft_delete_item(trashed_song_map, "file")
    trash_repo.soft_delete_item(trashed_folder_id, "folder")

    return {
        "root_id": root_id,
        "music_folder_id": music_folder_id,
        "sub_folder_id": sub_folder_id,
        "song1_map": song1_map,
        "song2_map": song2_map,
        "song3_map": song3_map,
        "non_audio_map": non_audio_map,
        "trashed_song_map": trashed_song_map,
        "folder_trashed_song_map": folder_trashed_song_map,
    }


def test_get_all_audio_files_returns_active_recursive_tracks_only(in_memory_db):
    seeded = _seed_audio_library(in_memory_db.main_db)
    repo = FileRepository(in_memory_db.main_db)

    audio_items = repo.get_all_audio_files()
    by_id = {item["id"]: item for item in audio_items}

    assert set(by_id.keys()) == {seeded["song1_map"], seeded["song2_map"], seeded["song3_map"]}
    assert by_id[seeded["song1_map"]]["folder_path"] == "TDrive"
    assert by_id[seeded["song2_map"]]["folder_path"] == "TDrive / Music"
    assert by_id[seeded["song3_map"]]["folder_path"] == "TDrive / Music / Jazz"
    assert seeded["non_audio_map"] not in by_id
    assert seeded["trashed_song_map"] not in by_id
    assert seeded["folder_trashed_song_map"] not in by_id


def test_playlist_manager_crud_persistence_and_hash_reconcile(in_memory_db, tmp_path):
    seeded = _seed_audio_library(in_memory_db.main_db)
    pm = PlaylistManager(storage_dir=str(tmp_path), filename="playlists.json", db_handler=in_memory_db.main_db)

    # Validation and creation
    assert pm.create_playlist("   ")["error_code"] == ErrorCode.INVALID_OPERATION
    created = pm.create_playlist("Favorites")
    assert created["success"] is True
    pl_id = created["playlist"]["id"]
    assert pm.create_playlist("favorites")["error_code"] == ErrorCode.ITEM_ALREADY_EXISTS

    # Add items (skips duplicates and non-audio)
    add_res = pm.add_items_to_playlist(
        pl_id,
        [seeded["song1_map"], seeded["song2_map"], seeded["song1_map"], seeded["non_audio_map"]],
    )
    assert add_res["success"] is True
    assert add_res["added"] == 2
    assert add_res["playlist"]["item_count"] == 2

    # Persistence check across new PlaylistManager instance
    pm2 = PlaylistManager(storage_dir=str(tmp_path), filename="playlists.json", db_handler=in_memory_db.main_db)
    detail = pm2.get_playlist_items(pl_id)
    assert detail["success"] is True
    assert [t["id"] for t in detail["playlist"]["items"]] == [seeded["song1_map"], seeded["song2_map"]]

    # Reorder and rename
    assert pm2.reorder_playlist_items(pl_id, [seeded["song2_map"], seeded["song1_map"]])["success"] is True
    reordered = pm2.get_playlist_items(pl_id)
    assert [t["id"] for t in reordered["playlist"]["items"]] == [seeded["song2_map"], seeded["song1_map"]]
    assert pm2.rename_playlist(pl_id, "Chill Mix")["playlist"]["name"] == "Chill Mix"

    # Simulated file move + rename via stale map_id reconciled via file_hash
    file_repo = FileRepository(in_memory_db.main_db)
    file_repo.rename_file(seeded["song1_map"], "intro_remastered.mp3")
    file_repo.move_file(seeded["song1_map"], seeded["sub_folder_id"])
    reconciled = pm2.get_playlist_items(pl_id)
    intro_entry = next(t for t in reconciled["playlist"]["items"] if t["file_hash"] == "hash_intro")
    assert intro_entry["name"] == "intro_remastered.mp3"
    assert intro_entry["folder_path"] == "TDrive / Music / Jazz"
    assert intro_entry["missing"] is False

    # Trashed track shows missing=True rather than crashing
    TrashRepository(in_memory_db.main_db).soft_delete_item(seeded["song2_map"], "file")
    after_trash = pm2.get_playlist_items(pl_id)
    trashed_entry = next(t for t in after_trash["playlist"]["items"] if t["file_hash"] == "hash_night")
    assert trashed_entry["missing"] is True

    # Remove track and delete playlist
    assert pm2.remove_item_from_playlist(pl_id, seeded["song2_map"])["playlist"]["item_count"] == 1
    assert pm2.delete_playlist(pl_id)["success"] is True
    assert pm2.get_playlists() == []


def test_audio_player_manager_controls_with_mock_vlc():
    fake_state_enum = SimpleNamespace(
        Playing=3,
        Paused=4,
        Buffering=2,
        Opening=1,
        Ended=6,
        Error=7,
        Stopped=5,
        NothingSpecial=0,
    )
    mock_player = MagicMock()
    mock_player.get_state.return_value = fake_state_enum.Playing
    mock_player.get_time.return_value = 12500
    mock_player.get_length.return_value = 95000

    mock_instance = MagicMock()
    mock_instance.media_player_new.return_value = mock_player
    mock_vlc = MagicMock(State=fake_state_enum)
    mock_vlc.Instance.return_value = mock_instance

    emitted = []
    with patch("core_app.application.preview.audio.player._load_vlc_module", return_value=mock_vlc):
        mgr = AudioPlayerManager(state_callback=emitted.append)
        res = mgr.play_url(42, "http://127.0.0.1:9999/stream/42?token=abc", file_name="track.flac")
        assert res["success"] is True
        mock_player.play.assert_called_once()

        mgr.poll_state()
        assert mgr.get_state()["state"] == "playing"
        assert mgr.get_state()["current_ms"] == 12500
        assert mgr.get_state()["duration_ms"] == 95000

        mgr.control("seek", 45000)
        mock_player.set_time.assert_called_with(45000)

        mgr.control("volume", 65)
        mock_player.audio_set_volume.assert_called_with(65)

        mgr.control("mute", 1)
        mock_player.audio_set_mute.assert_called_with(True)

        mgr.control("toggle", 0)
        assert mgr.get_state()["state"] == "paused"
        mock_player.set_pause.assert_called_with(1)

        mgr.control("toggle", 0)
        assert mgr.get_state()["state"] == "playing"
        mock_player.set_pause.assert_called_with(0)

        mock_player.get_state.return_value = fake_state_enum.Ended
        mgr.poll_state()
        assert mgr.get_state()["state"] == "ended"
        assert mgr.get_state()["current_ms"] == 95000

        mgr.cleanup()
        mock_player.release.assert_called_once()
        mock_instance.release.assert_called_once()
        assert len(emitted) >= 5


@pytest.mark.asyncio
async def test_service_and_bridge_audio_playlist_integration(web_bridge, tmp_path):
    seeded = _seed_audio_library(web_bridge.main_db)
    service = web_bridge.service
    bridge = web_bridge.bridge
    service.playlist_manager = PlaylistManager(
        storage_dir=str(tmp_path), filename="playlists.json", db_handler=web_bridge.main_db
    )

    states = []
    bridge.audio_state_changed.connect(lambda payload: states.append(json.loads(payload)))

    service.vendor_manager.is_installed = MagicMock(return_value=True)
    service.video_player.runner = object()
    service.video_player.get_stream_url = MagicMock(return_value="http://127.0.0.1:8888/stream/1?token=t")

    mock_vlc = MagicMock(
        State=SimpleNamespace(
            Playing=3, Paused=4, Buffering=2, Opening=1, Ended=6, Error=7, Stopped=5, NothingSpecial=0
        )
    )
    mock_vlc.Instance.return_value.media_player_new.return_value = MagicMock()

    with patch("core_app.application.preview.audio.player._load_vlc_module", return_value=mock_vlc):
        from PySide6.QtCore import QCoreApplication

        play_res = await service.play_audio(seeded["song1_map"])
        QCoreApplication.processEvents()
        assert play_res["success"] is True
        assert play_res["file_name"] == "intro.mp3"
        assert len(states) >= 1

        # Playing video must pause active audio playback
        await service.play_video(seeded["song2_map"])
        QCoreApplication.processEvents()
        assert service.audio_player.get_state()["state"] == "paused"

        # Async Bridge slots round-trip audio listing and playlists via queryResultReady
        results = {}

        def _capture(payload):
            if isinstance(payload, dict) and payload.get("request_id"):
                results[payload["request_id"]] = payload.get("data")

        import asyncio

        orig_loop = web_bridge.shared_state.loop
        orig_bridge_loop = bridge._loop
        running_loop = asyncio.get_running_loop()
        web_bridge.shared_state.loop = running_loop
        bridge._loop = running_loop
        bridge.queryResultReady.connect(_capture)
        try:

            async def _await_req(req_id, trigger):
                trigger()
                for _ in range(200):
                    QCoreApplication.processEvents()
                    if req_id in results:
                        return results[req_id]
                    await asyncio.sleep(0.01)
                raise TimeoutError(f"Timed out waiting for {req_id}")

            all_audio = await _await_req("aud_all", lambda: bridge.get_all_audio_files_async("aud_all"))
            assert all_audio["success"] is True
            assert len(all_audio["items"]) == 3

            created = await _await_req("pl_create", lambda: bridge.create_playlist_async("Road Trip", "pl_create"))
            assert created["success"] is True
            pl_id = created["playlist"]["id"]

            added = await _await_req(
                "pl_add",
                lambda: bridge.add_to_playlist_async(
                    pl_id, json.dumps([seeded["song1_map"], seeded["song3_map"]]), "pl_add"
                ),
            )
            assert added["success"] is True
            assert added["added"] == 2

            items_res = await _await_req("pl_items", lambda: bridge.get_playlist_items_async(pl_id, "pl_items"))
            assert items_res["success"] is True
            assert len(items_res["playlist"]["items"]) == 2
        finally:
            bridge.queryResultReady.disconnect(_capture)
            web_bridge.shared_state.loop = orig_loop
            bridge._loop = orig_bridge_loop

        # Preloading an active track warms initial chunk in StreamBuffer
        service.buffer.read = AsyncMock(return_value=b"warm")
        await service.preload_audio(seeded["song2_map"])
        service.buffer.read.assert_awaited_once()
        # Preload handles unknown IDs gracefully without raising
        await service.preload_audio(999999)


@pytest.mark.asyncio
async def test_play_audio_stale_request_ignored_on_rapid_switch(web_bridge):
    import asyncio

    seeded = _seed_audio_library(web_bridge.main_db)
    service = web_bridge.service

    first_entered = asyncio.Event()
    allow_first_resume = asyncio.Event()
    start_calls = 0

    async def controlled_start():
        nonlocal start_calls
        start_calls += 1
        if start_calls == 1:
            first_entered.set()
            await allow_first_resume.wait()
        service.video_player.runner = object()

    service.vendor_manager.is_installed = MagicMock(return_value=True)
    service.video_player.runner = None
    service.video_player.start = controlled_start
    service.video_player.get_stream_url = MagicMock(
        side_effect=lambda fid: f"http://127.0.0.1:8888/stream/{fid}?token=t"
    )
    service.audio_player.play_url = MagicMock(
        side_effect=lambda fid, url, file_name="": {
            "success": True,
            "state": {"file_id": fid, "file_name": file_name, "state": "buffering"},
        }
    )

    task1 = asyncio.create_task(service.play_audio(seeded["song1_map"]))
    await asyncio.wait_for(first_entered.wait(), timeout=5.0)

    res2 = await service.play_audio(seeded["song2_map"])
    assert res2["success"] is True
    assert not res2.get("stale")

    allow_first_resume.set()
    res1 = await task1
    assert res1["success"] is True
    assert res1["stale"] is True

    service.audio_player.play_url.assert_called_once()
    assert service.audio_player.play_url.call_args[0][0] == seeded["song2_map"]

    # Stopping playback also invalidates an in-flight play_audio call
    start_calls = 0
    first_entered.clear()
    allow_first_resume.clear()
    service.video_player.runner = None
    task3 = asyncio.create_task(service.play_audio(seeded["song1_map"]))
    await asyncio.wait_for(first_entered.wait(), timeout=5.0)
    service.control_audio("stop", 0)
    allow_first_resume.set()
    res3 = await task3
    assert res3["stale"] is True
    assert service.audio_player.play_url.call_count == 1


def test_audio_player_manager_volume_sync_seek_from_ended_and_worker_offload():
    fake_state_enum = SimpleNamespace(
        Playing=3,
        Paused=4,
        Buffering=2,
        Opening=1,
        Ended=6,
        Error=7,
        Stopped=5,
        NothingSpecial=0,
    )
    mock_player = MagicMock()
    mock_player.get_state.return_value = fake_state_enum.Opening
    mock_player.get_time.return_value = 0
    mock_player.get_length.return_value = 120000
    mock_instance = MagicMock()
    mock_instance.media_player_new.return_value = mock_player
    mock_vlc = MagicMock(State=fake_state_enum)
    mock_vlc.Instance.return_value = mock_instance

    with patch("core_app.application.preview.audio.player._load_vlc_module", return_value=mock_vlc):
        mgr = AudioPlayerManager()
        mgr.control("volume", 35)
        mgr.control("mute", 1)
        mgr.play_url(11, "http://127.0.0.1:8000/stream/11?token=t", file_name="song.mp3")

        # Initial poll in Opening state leaves volume dirty; once Playing starts, it re-applies volume/mute
        mgr.poll_state()
        mock_player.audio_set_volume.reset_mock()
        mock_player.audio_set_mute.reset_mock()
        mock_player.get_state.return_value = fake_state_enum.Playing
        mgr.poll_state()
        mock_player.audio_set_volume.assert_called_once_with(35)
        mock_player.audio_set_mute.assert_called_once_with(True)

        # Seek-hold suppresses stale pre-seek get_time() within SEEK_HOLD_SECONDS
        mgr.control("seek", 50000)
        mock_player.get_time.return_value = 500
        mgr.poll_state()
        assert mgr.get_state()["current_ms"] == 50000

        # Once VLC catches up near target, poll updates normally
        mock_player.get_time.return_value = 50800
        mgr.poll_state()
        assert mgr.get_state()["current_ms"] == 50800

        # Non-blocking poll_state returns cleanly if _vlc_lock is held
        assert mgr._vlc_lock.acquire()
        try:
            mock_player.get_state.reset_mock()
            mgr.poll_state()
            mock_player.get_state.assert_not_called()
        finally:
            mgr._vlc_lock.release()

        # Seeking from Ended state restarts playback before set_time
        mock_player.get_state.return_value = fake_state_enum.Ended
        mgr.poll_state()
        assert mgr.get_state()["state"] == "ended"
        mock_player.stop.reset_mock()
        mock_player.play.reset_mock()
        mock_player.set_time.reset_mock()
        res = mgr.dispatch_control("seek", 15000)
        assert res["success"] is True
        assert res["state"]["state"] == "playing"
        assert res["state"]["current_ms"] == 15000
        mgr.cleanup()
        mock_player.stop.assert_called()
        mock_player.play.assert_called()
        mock_player.set_time.assert_called_with(15000)


def test_playlist_manager_account_scope_and_mtime_cache(in_memory_db, tmp_path):
    seeded = _seed_audio_library(in_memory_db.main_db)
    active_account = {"api_id": 1001}
    pm = PlaylistManager(
        storage_dir=str(tmp_path),
        filename="playlists.json",
        db_handler=in_memory_db.main_db,
        account_scope_getter=lambda: active_account["api_id"],
    )
    pl1 = pm.create_playlist("Account One Mix")
    assert pl1["success"] is True
    pm.add_items_to_playlist(pl1["playlist"]["id"], [seeded["song1_map"]])

    # Switching account_scope isolates playlists to a separate file
    active_account["api_id"] = 2002
    assert pm.get_playlists() == []
    pl2 = pm.create_playlist("Account Two Mix")
    assert pl2["success"] is True
    assert (tmp_path / "playlists_1001.json").exists()
    assert (tmp_path / "playlists_2002.json").exists()

    # Mtime cache avoids re-opening unchanged JSON file on repeated reads
    with patch("builtins.open", side_effect=AssertionError("unexpected disk read")) as _:
        assert len(pm.get_playlists()) == 1

    # Switch back and verify Account 1 playlist still intact
    active_account["api_id"] = 1001
    pls1 = pm.get_playlists()
    assert [p["name"] for p in pls1] == ["Account One Mix"]


@pytest.mark.asyncio
async def test_play_audio_rejects_trashed_or_missing_and_opus_indexed(web_bridge):
    seeded = _seed_audio_library(web_bridge.main_db)
    file_repo = FileRepository(web_bridge.main_db)
    _, opus_map = file_repo.add_file(
        seeded["music_folder_id"], "voice.opus", time.time(), file_hash="hash_opus", size=4096
    )

    all_ids = {item["id"] for item in file_repo.get_all_audio_files()}
    assert opus_map in all_ids

    web_bridge.service.vendor_manager.is_installed = MagicMock(return_value=True)
    res_trashed = await web_bridge.service.play_audio(seeded["trashed_song_map"])
    assert res_trashed["success"] is False
    assert res_trashed["error_code"] == ErrorCode.PATH_NOT_FOUND

    res_missing = await web_bridge.service.play_audio(999999)
    assert res_missing["success"] is False
    assert res_missing["error_code"] == ErrorCode.PATH_NOT_FOUND


@pytest.mark.asyncio
async def test_audio_player_uses_low_network_caching_and_service_prewarms(web_bridge):
    import asyncio

    seeded = _seed_audio_library(web_bridge.main_db)
    service = web_bridge.service
    service.vendor_manager.is_installed = MagicMock(return_value=True)
    service.video_player.runner = object()
    service.video_player.get_stream_url = MagicMock(return_value="http://127.0.0.1:8888/stream/1?token=t")

    fake_state_enum = SimpleNamespace(
        Playing=3, Paused=4, Buffering=2, Opening=1, Ended=6, Error=7, Stopped=5, NothingSpecial=0
    )
    mock_vlc = MagicMock(State=fake_state_enum)
    mock_vlc.Instance.return_value.media_player_new.return_value = MagicMock()

    with patch("core_app.application.preview.audio.player._load_vlc_module", return_value=mock_vlc):
        mgr = AudioPlayerManager()
        mgr.play_url(1, "http://127.0.0.1:8888/stream/1?token=t", file_name="intro.mp3")
        mock_vlc.Instance.assert_called_once_with("--no-video", "--network-caching=250", "--quiet")
        mgr.cleanup()

    prewarmed = []

    def _capture_bg(coro):
        prewarmed.append(coro)
        coro.close()
        return None

    service._schedule_background_task = MagicMock(side_effect=_capture_bg)
    service.buffer.prewarm_stream = MagicMock(side_effect=lambda *a, **kw: asyncio.sleep(0))

    with patch("core_app.application.preview.audio.player._load_vlc_module", return_value=mock_vlc):
        vid_res = await service.play_video(seeded["song1_map"])
        assert vid_res["success"] is True
        aud_res = await service.play_audio(seeded["song2_map"])
        assert aud_res["success"] is True

    assert service.buffer.prewarm_stream.call_count == 2
    assert service.buffer.prewarm_stream.call_args_list[0].kwargs["category"] == "video_chunk"
    assert service.buffer.prewarm_stream.call_args_list[1].kwargs["category"] == "audio_chunk"

    service.buffer.read = AsyncMock(return_value=b"head")
    await service.preload_audio(seeded["song1_map"])
    assert service.buffer.read.call_args.kwargs["readahead"] is False


def test_audio_player_startup_grace_and_timer_release(qapp):
    fake_state_enum = SimpleNamespace(
        Playing=3,
        Paused=4,
        Buffering=2,
        Opening=1,
        Ended=6,
        Error=7,
        Stopped=5,
        NothingSpecial=0,
    )
    mock_player = MagicMock()
    mock_player.get_state.return_value = fake_state_enum.NothingSpecial
    mock_player.get_time.return_value = -1
    mock_player.get_length.return_value = 0
    mock_instance = MagicMock()
    mock_instance.media_player_new.return_value = mock_player
    mock_vlc = MagicMock(State=fake_state_enum)
    mock_vlc.Instance.return_value = mock_instance

    from core_app.presentation.native_ui.qt_polling_timer import create_qt_polling_timer

    emitted = []
    with patch("core_app.application.preview.audio.player._load_vlc_module", return_value=mock_vlc):
        mgr = AudioPlayerManager(state_callback=emitted.append, timer_factory=create_qt_polling_timer)
        assert mgr._timer is not None
        mgr.play_url(10, "http://127.0.0.1:8888/stream/10?token=t", file_name="cold.mp3")
        assert mgr._timer.isActive() is True

        # Cold startup NothingSpecial/Stopped inside grace window must remain buffering and keep timer running
        mgr.poll_state()
        assert mgr.get_state()["state"] == "buffering"
        assert mgr._timer.isActive() is True

        # Expired grace window allows transition to stopped and halts timer
        mgr._startup_grace_until = time.monotonic() - 0.1
        mock_player.get_state.return_value = fake_state_enum.Stopped
        mgr.poll_state()
        assert mgr.get_state()["state"] == "stopped"
        assert mgr._timer.isActive() is False

        # Reinstall cleanup(release_timer=False) preserves timer and callback; default cleanup releases both
        mgr.cleanup(release_timer=False)
        assert mgr._timer is not None
        assert mgr._state_callback is not None

        mgr.cleanup(release_timer=True)
        assert mgr._timer is None
        assert mgr._state_callback is None


def test_audio_player_headless_with_fake_polling_timer_port():
    class _FakeTimer:
        def __init__(self, interval_ms, callback):
            self.interval_ms = interval_ms
            self.callback = callback
            self.active = False
            self.disposed = False

        def start(self):
            self.active = True

        def stop(self):
            self.active = False

        def is_active(self):
            return self.active

        def dispose(self):
            self.disposed = True
            self.active = False

    created = []

    def _factory(interval_ms, callback):
        timer = _FakeTimer(interval_ms, callback)
        created.append(timer)
        return timer

    fake_state_enum = SimpleNamespace(
        Playing=3,
        Paused=4,
        Buffering=2,
        Opening=1,
        Ended=6,
        Error=7,
        Stopped=5,
        NothingSpecial=0,
    )
    mock_player = MagicMock()
    mock_player.get_state.return_value = fake_state_enum.Stopped
    mock_player.get_time.return_value = 0
    mock_player.get_length.return_value = 0
    mock_instance = MagicMock()
    mock_instance.media_player_new.return_value = mock_player
    mock_vlc = MagicMock(State=fake_state_enum)
    mock_vlc.Instance.return_value = mock_instance

    with patch("core_app.application.preview.audio.player._load_vlc_module", return_value=mock_vlc):
        mgr = AudioPlayerManager(state_callback=lambda _s: None, timer_factory=_factory)
        assert len(created) == 1
        timer = created[0]
        assert timer.interval_ms == 250
        mgr.play_url(11, "http://127.0.0.1:8888/stream/11?token=t", file_name="headless.mp3")
        assert timer.is_active() is True
        mgr.cleanup(release_timer=False)
        assert timer.is_active() is False
        assert timer.disposed is False
        mgr.cleanup(release_timer=True)
        assert timer.disposed is True
        assert mgr._timer is None


def test_audio_player_error_restart_and_deferred_seek_from_ended():
    fake_state_enum = SimpleNamespace(
        Playing=3,
        Paused=4,
        Buffering=2,
        Opening=1,
        Ended=6,
        Error=7,
        Stopped=5,
        NothingSpecial=0,
    )
    mock_player = MagicMock()
    mock_player.get_state.return_value = fake_state_enum.Error
    mock_player.get_time.return_value = 0
    mock_player.get_length.return_value = 90000
    mock_instance = MagicMock()
    mock_instance.media_player_new.return_value = mock_player
    mock_vlc = MagicMock(State=fake_state_enum)
    mock_vlc.Instance.return_value = mock_instance

    with patch("core_app.application.preview.audio.player._load_vlc_module", return_value=mock_vlc):
        mgr = AudioPlayerManager()
        mgr.play_url(21, "http://127.0.0.1:8888/stream/21?token=t", file_name="retry.mp3")
        mgr.poll_state()
        assert mgr.get_state()["state"] == "error"

        # Toggle from error state must restart playback (stop + play) instead of set_pause(0)
        mock_player.stop.reset_mock()
        mock_player.play.reset_mock()
        mock_player.set_pause.reset_mock()
        mgr.control("toggle", 0)
        mock_player.stop.assert_called_once()
        mock_player.play.assert_called_once()
        mock_player.set_pause.assert_not_called()

        # Resume from error state also restarts playback
        mgr._state = "error"
        mock_player.stop.reset_mock()
        mock_player.play.reset_mock()
        mgr.control("resume", 0)
        mock_player.stop.assert_called_once()
        mock_player.play.assert_called_once()

        # Seek from ended restarts and re-applies set_time once VLC reaches Playing
        mock_player.get_state.return_value = fake_state_enum.Ended
        mgr.poll_state()
        assert mgr.get_state()["state"] == "ended"
        mock_player.set_time.reset_mock()
        mgr.control("seek", 1200)
        assert mgr._pending_seek_apply is True

        mock_player.get_state.return_value = fake_state_enum.Opening
        mgr.poll_state()
        assert mgr._pending_seek_apply is True

        mock_player.set_time.reset_mock()
        mock_player.get_state.return_value = fake_state_enum.Playing
        mock_player.get_time.return_value = 0
        mgr.poll_state()
        mock_player.set_time.assert_called_once_with(1200)
        assert mgr._pending_seek_apply is False
        assert mgr.get_state()["current_ms"] == 1200
        mgr.cleanup()


@pytest.mark.asyncio
async def test_service_audio_stream_cancel_and_m4a_tail_preload(web_bridge):
    import asyncio

    seeded = _seed_audio_library(web_bridge.main_db)
    file_repo = FileRepository(web_bridge.main_db)
    m4a_content_id, large_m4a_map = file_repo.add_file(
        seeded["music_folder_id"],
        "concert.m4a",
        time.time(),
        file_hash="hash_large_m4a",
        size=20 * 1024 * 1024,
    )
    service = web_bridge.service
    orig_loop = service._shared_state.loop
    service._shared_state.loop = asyncio.get_running_loop()
    try:
        service.vendor_manager.is_installed = MagicMock(return_value=True)
        service.video_player.runner = object()
        service.video_player.get_stream_url = MagicMock(
            side_effect=lambda fid: f"http://127.0.0.1:8888/stream/{fid}?token=t"
        )
        service.audio_player.play_url = MagicMock(
            side_effect=lambda fid, url, file_name="": {
                "success": True,
                "state": {"file_id": fid, "file_name": file_name, "state": "buffering"},
            }
        )
        service.audio_player.dispatch_control = MagicMock(return_value={"success": True, "state": {"state": "stopped"}})
        service.buffer.cancel_readaheads = MagicMock()

        async def _slow_prewarm(*args, **kwargs):
            await asyncio.sleep(10)

        service.buffer.prewarm_stream = MagicMock(side_effect=_slow_prewarm)

        await service.play_audio(seeded["song1_map"])
        first_task = service._audio_prewarm_task
        assert first_task is not None and not first_task.done()

        # Switching tracks cancels previous prewarm and readaheads
        await service.play_audio(large_m4a_map)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first_task, timeout=1.0)
        assert first_task.cancelled()
        service.buffer.cancel_readaheads.assert_called()

        # control_audio("stop") cancels current track prewarm and readaheads
        second_task = service._audio_prewarm_task
        assert second_task is not None and not second_task.done()
        service.control_audio("stop", 0)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(second_task, timeout=1.0)
        assert second_task.cancelled()
        service.buffer.cancel_readaheads.assert_any_call(m4a_content_id)

        # Multi-chunk .m4a preload warms both head and EOF trailer
        service.buffer.read = AsyncMock(return_value=b"bytes")
        await service.preload_audio(large_m4a_map)
        assert service.buffer.read.await_count == 2
        offsets = [call.args[1] for call in service.buffer.read.call_args_list]
        assert offsets[0] == 0
        assert offsets[1] == (20 * 1024 * 1024) - 65536
    finally:
        service.stop_audio_stream()
        service._shared_state.loop = orig_loop


def test_playlist_manager_lazy_file_init_and_string_map_id_removal(in_memory_db, tmp_path):
    seeded = _seed_audio_library(in_memory_db.main_db)
    scope = {"api_id": None}
    pm = PlaylistManager(
        storage_dir=str(tmp_path),
        filename="playlists.json",
        db_handler=in_memory_db.main_db,
        account_scope_getter=lambda: scope["api_id"],
    )
    assert not (tmp_path / "playlists.json").exists()

    scope["api_id"] = 9009
    created = pm.create_playlist("Lazy Mix")
    pl_id = created["playlist"]["id"]
    pm.add_items_to_playlist(pl_id, [seeded["song1_map"]])
    assert (tmp_path / "playlists_9009.json").exists()
    assert not (tmp_path / "playlists.json").exists()

    # Simulate legacy/stringified map_id persisted in JSON and ensure int normalization removes it
    scoped_path = tmp_path / "playlists_9009.json"
    raw = json.loads(scoped_path.read_text(encoding="utf-8"))
    raw["playlists"][0]["items"][0]["map_id"] = str(seeded["song1_map"])
    scoped_path.write_text(json.dumps(raw), encoding="utf-8")

    removed = pm.remove_item_from_playlist(pl_id, seeded["song1_map"])
    assert removed["success"] is True
    assert removed["playlist"]["item_count"] == 0

    invalid = pm.remove_item_from_playlist(pl_id, "not-an-int")
    assert invalid["success"] is False
    assert invalid["error_code"] == ErrorCode.INVALID_OPERATION
