"""Unit tests for VideoPlayerWidget enhancements: theme sync, lock-hide, context menu, and subtitles."""

import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PySide6.QtCore import QEvent, QMimeData, Qt, QUrl
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.presentation.native_ui.widgets.video_player_theme import (
    build_player_menu_stylesheet,
    get_video_player_palette,
)
from core_app.presentation.native_ui.widgets.video_player_widget import VideoPlayerWidget
from core_app.presentation.native_ui.widgets.video_subtitle_support import (
    CloudSubtitlePickerDialog,
    decode_subtitle_bytes,
    find_matching_cloud_subtitles,
    is_subtitle_file,
    prepare_utf8_subtitle_bytes,
    prepare_utf8_subtitle_file,
)


def _make_fake_vlc():
    return SimpleNamespace(
        State=SimpleNamespace(
            NothingSpecial=0,
            Opening=1,
            Buffering=2,
            Playing=3,
            Paused=4,
            Stopped=5,
            Ended=6,
            Error=7,
        ),
        MediaSlaveType=SimpleNamespace(subtitle=0, audio=1),
    )


def _create_player_widget(qapp, theme: str = "dark", stream_url: str = "http://127.0.0.1:9999/stream/1?token=t"):
    fake_vlc = _make_fake_vlc()
    fake_player = MagicMock()
    fake_player.get_state.return_value = fake_vlc.State.Playing
    fake_player.get_time.return_value = 1000
    fake_player.get_length.return_value = 60000
    fake_player.get_position.return_value = 0.05
    fake_player.audio_get_track_description.return_value = [(-1, b"Disable"), (1, b"English"), (2, b"Japanese")]
    fake_player.audio_get_track.return_value = 1
    fake_player.video_get_spu_description.return_value = [(-1, b"Disable"), (3, b"Chinese")]
    fake_player.video_get_spu.return_value = 3
    fake_player.add_slave.return_value = 0
    fake_player.video_set_subtitle_file.return_value = 1

    fake_media = MagicMock()
    fake_instance = MagicMock()
    fake_instance.media_player_new.return_value = fake_player
    fake_instance.media_new.return_value = fake_media

    patch_vlc = patch(
        "core_app.presentation.native_ui.widgets.video_player_widget._load_vlc_module",
        return_value=fake_vlc,
    )
    patch_inst = patch(
        "core_app.presentation.native_ui.widgets.video_player_widget.vlc_runtime.get_shared_video_instance",
        return_value=fake_instance,
    )
    patch_shared = patch(
        "core_app.presentation.native_ui.widgets.video_player_widget.vlc_runtime.is_shared_video_instance",
        return_value=True,
    )
    patch_vlc.start()
    patch_inst.start()
    patch_shared.start()
    widget = VideoPlayerWidget(stream_url, "movie.mp4", auto_start=False, theme=theme)
    return widget, fake_vlc, fake_player, (patch_vlc, patch_inst, patch_shared)


def _stop_patches(patches):
    for p in patches:
        p.stop()


class TestVideoPlayerTheme:
    def test_palette_tokens_follow_light_and_dark(self):
        light = get_video_player_palette("light")
        dark = get_video_player_palette("dark")
        assert light["is_dark"] is False
        assert light["accent"] == "#2563EB"
        assert dark["is_dark"] is True
        assert dark["accent"] == "#4F86E8"
        assert "#FFFFFF" in build_player_menu_stylesheet("light")
        assert "#1C2029" in build_player_menu_stylesheet("dark")

    def test_apply_theme_updates_widget_and_keeps_video_frame_black(self, qapp):
        widget, _vlc, _player, patches = _create_player_widget(qapp, theme="light")
        try:
            assert widget._theme == "light"
            assert widget.bottom_capsule._theme == "light"
            assert widget.top_bar._theme == "light"
            assert widget.position_slider._theme == "light"
            assert widget.video_frame.palette().color(widget.video_frame.backgroundRole()) == Qt.GlobalColor.black

            widget.apply_theme("dark")
            assert widget._theme == "dark"
            assert widget.bottom_capsule._theme == "dark"
            assert widget.top_bar._theme == "dark"
            assert widget.position_slider._theme == "dark"
            assert widget.loading_overlay._theme == "dark"
            assert widget.collapse_handle._theme == "dark"
            assert widget.osd_overlay._theme == "dark"
        finally:
            widget.close_player()
            widget.deleteLater()
            _stop_patches(patches)


class TestVideoPlayerCollapseAndMenu:
    def test_manual_collapse_locks_controls_and_mouse_move_does_not_expand(self, qapp):
        widget, fake_vlc, fake_player, patches = _create_player_widget(qapp)
        try:
            widget.show()
            widget.resize(800, 600)
            QApplication.processEvents()

            widget.set_controls_collapsed(True, show_osd=False)
            assert widget._controls_collapsed is True
            assert widget._controls_visible is False

            # show_controls must be a no-op while collapsed
            widget.show_controls()
            assert widget._controls_visible is False

            # load_media resets collapse state
            widget.load_media("http://127.0.0.1:9999/stream/2?token=t", "next.mp4", auto_start=False)
            assert widget._controls_collapsed is False

            # Auto-expand on Ended
            widget.set_controls_collapsed(True, show_osd=False)
            assert widget._controls_collapsed is True
            fake_player.get_state.return_value = fake_vlc.State.Ended
            widget.update_ui()
            assert widget._controls_collapsed is False
        finally:
            widget.close_player()
            widget.deleteLater()
            _stop_patches(patches)

    def test_key_h_toggles_collapse(self, qapp):
        widget, _vlc, _player, patches = _create_player_widget(qapp)
        try:
            widget.show()
            QApplication.processEvents()
            widget._is_player_window_active = lambda: True

            press_h = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_H, Qt.KeyboardModifier.NoModifier)
            handled = widget.eventFilter(widget, press_h)
            assert handled is True
            assert widget._controls_collapsed is True

            handled2 = widget.eventFilter(widget, press_h)
            assert handled2 is True
            assert widget._controls_collapsed is False
        finally:
            widget.close_player()
            widget.deleteLater()
            _stop_patches(patches)

    def test_context_menu_contains_expected_actions(self, qapp):
        widget, _vlc, _player, patches = _create_player_widget(qapp)
        try:
            widget.set_cloud_subtitle_provider(lambda _u: (1, []), lambda *_a: None)
            menu = widget._build_context_menu()
            actions = menu.actions()
            labels = [act.text() for act in actions if not act.isSeparator()]
            assert len(labels) >= 7
            # Verify submenus exist: speed, audio, subtitles
            submenus = [act.menu() for act in actions if act.menu() is not None]
            assert len(submenus) == 3
            sub_menu_actions = [a.text() for a in submenus[2].actions() if not a.isSeparator()]
            # Import Local + Import Cloud + Disable + Chinese
            assert len(sub_menu_actions) >= 4
        finally:
            widget.close_player()
            widget.deleteLater()
            _stop_patches(patches)


class TestSubtitleSupportAndImport:
    def test_decode_and_prepare_utf8_subtitle_encodings(self, tmp_path):
        sample = "1\n00:00:01,000 --> 00:00:03,000\n中文字幕測試\n"
        assert is_subtitle_file("demo.SRT") is True
        assert is_subtitle_file("demo.ass") is True
        assert is_subtitle_file("demo.mp4") is False

        # UTF-8 BOM
        assert decode_subtitle_bytes(sample.encode("utf-8-sig")) == sample
        # UTF-16
        assert decode_subtitle_bytes(sample.encode("utf-16")) == sample
        # Big5 / CP950
        assert decode_subtitle_bytes(sample.encode("cp950")) == sample
        # Binary guard
        assert decode_subtitle_bytes(b"\x00\x01\x02\x00\x03\x04") is None

        src = tmp_path / "big5_sub.srt"
        src.write_bytes(sample.encode("cp950"))
        out_path = prepare_utf8_subtitle_file(str(src), str(tmp_path / "out"))
        assert os.path.isfile(out_path)
        assert open(out_path, "rb").read().decode("utf-8") == sample

        out_bytes = prepare_utf8_subtitle_bytes(sample.encode("cp950"), "cloud.ass", str(tmp_path / "out2"))
        assert out_bytes.endswith(".ass")
        assert open(out_bytes, "rb").read().decode("utf-8") == sample

    def test_find_matching_cloud_subtitles_priority(self):
        rows = [
            {"id": 1, "name": "other.srt", "folder_id": 10},
            {"id": 2, "name": "movie.en.srt", "folder_id": 10},
            {"id": 3, "name": "movie.zh-TW.ass", "folder_id": 10},
            {"id": 4, "name": "movie.srt", "folder_id": 10},
            {"id": 5, "name": "movie.srt", "folder_id": 99},
        ]
        matches = find_matching_cloud_subtitles("movie.mp4", 10, rows)
        assert [m["id"] for m in matches] == [4, 3, 2]

    def test_local_attach_fallback_and_drop(self, qapp, tmp_path):
        sub_file = tmp_path / "demo.srt"
        sub_file.write_text("1\n00:00:00,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
        widget, _vlc, fake_player, patches = _create_player_widget(qapp)
        try:
            assert widget.subtitle_track_button.isHidden() is False
            ok = widget.import_subtitle_from_path(str(sub_file))
            assert ok is True
            fake_player.add_slave.assert_called_once()

            # Fallback when add_slave is unavailable
            del fake_player.add_slave
            mime = QMimeData()
            mime.setUrls([QUrl.fromLocalFile(str(sub_file))])
            assert widget._mime_has_subtitle(mime) is True
            assert widget._handle_subtitle_drop(mime) is True
            fake_player.video_set_subtitle_file.assert_called_once()

            temp_dir = widget._subtitle_temp_dir
            assert temp_dir and os.path.isdir(temp_dir)
            widget.close_player()
            assert not os.path.isdir(temp_dir)
        finally:
            if not widget._is_closed:
                widget.close_player()
            widget.deleteLater()
            _stop_patches(patches)

    def test_cloud_subtitle_picker_pins_same_folder_and_filters(self, qapp):
        rows = [
            {"id": 1, "name": "alpha.srt", "folder_id": 2, "folder_path": "TDrive / Other", "size": "12 KB"},
            {"id": 2, "name": "zeta.srt", "folder_id": 5, "folder_path": "TDrive / Movies", "size": "15 KB"},
        ]
        dialog = CloudSubtitlePickerDialog(rows, current_folder_id=5, theme="light")
        try:
            assert dialog.list_widget.count() == 2
            first = dialog.list_widget.item(0).data(Qt.ItemDataRole.UserRole)
            assert first["id"] == 2

            dialog.search_input.setText("alpha")
            assert dialog.list_widget.count() == 1
            filtered = dialog.list_widget.item(0).data(Qt.ItemDataRole.UserRole)
            assert filtered["id"] == 1
        finally:
            dialog.deleteLater()


class TestFileRepositorySubtitleQueries:
    def test_get_all_subtitle_files_and_folder_id(self, in_memory_db):
        main_db = in_memory_db.main_db
        repo = FileRepository(main_db)
        with main_db.transaction() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
            root_id = int(cursor.fetchone()["id"])
            cursor.execute(
                "INSERT INTO folders (parent_id, name, total_size, modif_date) VALUES (?, 'Movies', 0, 1.0)",
                (root_id,),
            )
            movies_id = int(cursor.lastrowid)

        _fid1, video_map_id = repo.add_file(movies_id, "film.mp4", modif_date_ts=1.0, file_hash="h1", size=1000)
        _fid2, sub_map_id = repo.add_file(movies_id, "film.zh-TW.srt", modif_date_ts=1.0, file_hash="h2", size=200)
        _fid3, _txt_map_id = repo.add_file(movies_id, "notes.txt", modif_date_ts=1.0, file_hash="h3", size=50)

        assert repo.get_file_folder_id(video_map_id) == movies_id
        assert repo.get_file_folder_id(999999) is None

        subs = repo.get_all_subtitle_files()
        assert len(subs) == 1
        assert subs[0]["id"] == sub_map_id
        assert subs[0]["folder_id"] == movies_id
        assert subs[0]["name"] == "film.zh-TW.srt"
