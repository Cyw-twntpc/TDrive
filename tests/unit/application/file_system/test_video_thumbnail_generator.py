"""Unit tests for VideoThumbnailGenerator 25% static cover and 8-frame Animated WebP generation."""

import io
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
from PIL import Image

from core_app.application.file_system.thumbnail import video_generator as vg
from core_app.application.file_system.thumbnail.video_generator import VideoThumbnailGenerator


def _jpeg_bytes(color=(10, 20, 30), size=(320, 180)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _create_mp4(tmp_path: Path, name: str, frames: int = 12, size=(480, 270), distinct: bool = True) -> Path:
    import cv2

    path = tmp_path / name
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 10.0, size)
    width, height = size
    for idx in range(frames):
        if distinct:
            frame = np.zeros((height, width, 3), dtype=np.uint8)
            frame[:, : width // 2] = (idx * 20, 255 - idx * 20, (idx * 37) % 256)
            frame[:, width // 2 :] = ((idx * 53) % 256, idx * 17, 255 - idx * 15)
        else:
            frame = np.full((height, width, 3), (40, 120, 200), dtype=np.uint8)
        writer.write(frame)
    writer.release()
    return path


def _fake_cv2(frame_count=100, opened=True, read_result=(True, None)):
    cap = MagicMock()
    cap.isOpened.return_value = opened
    cap.get.return_value = frame_count
    cap.read.return_value = read_result
    cv2 = MagicMock()
    cv2.VideoCapture.return_value = cap
    cv2.CAP_PROP_FRAME_COUNT = 7
    cv2.CAP_PROP_POS_FRAMES = 1
    cv2.COLOR_BGR2RGB = 4
    frame = np.zeros((32, 32, 3), dtype=np.uint8)
    cv2.cvtColor.side_effect = lambda f, code: frame
    cap.read.return_value = (read_result[0], frame if read_result[0] else read_result[1])
    return cv2, cap, frame


class TestGenerateStaticThumbnail:
    def test_generate_defaults_to_25_percent_and_clamps_ratio(self, tmp_path):
        for ratio, expected_target in ((0.25, 25), ("invalid", 25), (2.0, 99), (-5.0, 0)):
            cv2, cap, _frame = _fake_cv2(frame_count=100)
            with (
                patch.dict("sys.modules", {"cv2": cv2}),
                patch.object(vg, "_encode_rgb_thumbnail", return_value=b"jpeg_data"),
            ):
                assert VideoThumbnailGenerator.generate(str(tmp_path / "v.mp4"), ratio=ratio) == b"jpeg_data"
            cap.set.assert_called_once_with(cv2.CAP_PROP_POS_FRAMES, expected_target)

    def test_generate_frame_count_zero_uses_frame_75_and_retries_zero(self, tmp_path):
        cv2, cap, _frame = _fake_cv2(frame_count=0)
        cap.read.side_effect = [(False, None), (True, np.zeros((16, 16, 3), dtype=np.uint8))]
        with (
            patch.dict("sys.modules", {"cv2": cv2}),
            patch.object(vg, "_encode_rgb_thumbnail", return_value=b"ok"),
            patch.object(vg, "_generate_with_ffmpeg") as mock_ffmpeg,
        ):
            assert VideoThumbnailGenerator.generate(str(tmp_path / "v.mp4")) == b"ok"
        assert [c.args for c in cap.set.call_args_list] == [
            (cv2.CAP_PROP_POS_FRAMES, 75),
            (cv2.CAP_PROP_POS_FRAMES, 0),
        ]
        mock_ffmpeg.assert_not_called()

    def test_generate_failures_fall_back_to_ffmpeg_with_clamped_ratio(self, tmp_path):
        # VideoCapture failed to open
        cv2, _cap, _frame = _fake_cv2(opened=False)
        with (
            patch.dict("sys.modules", {"cv2": cv2}),
            patch.object(vg, "_generate_with_ffmpeg", return_value=b"fb") as mock_ffmpeg,
        ):
            assert VideoThumbnailGenerator.generate(str(tmp_path / "v.mp4"), ratio=3.0) == b"fb"
        mock_ffmpeg.assert_called_once_with(str(tmp_path / "v.mp4"), ratio=0.99)

        # Both decodes fail
        cv2, cap, _frame = _fake_cv2(frame_count=10)
        cap.read.return_value = (False, None)
        with (
            patch.dict("sys.modules", {"cv2": cv2}),
            patch.object(vg, "_generate_with_ffmpeg", return_value=None) as mock_ffmpeg,
        ):
            assert VideoThumbnailGenerator.generate(str(tmp_path / "v.mp4"), ratio=-1.0) is None
        mock_ffmpeg.assert_called_once_with(str(tmp_path / "v.mp4"), ratio=0.0)
        assert cap.read.call_count == 2

        # Encoding captured frame returns empty
        cv2, _cap, _frame = _fake_cv2(frame_count=10)
        with (
            patch.dict("sys.modules", {"cv2": cv2}),
            patch.object(vg, "_encode_rgb_thumbnail", return_value=None),
            patch.object(vg, "_generate_with_ffmpeg", return_value=b"fb2") as mock_ffmpeg,
        ):
            assert VideoThumbnailGenerator.generate(str(tmp_path / "v.mp4")) == b"fb2"
        mock_ffmpeg.assert_called_once_with(str(tmp_path / "v.mp4"), ratio=0.25)

    def test_generate_import_error_and_exception_fall_back(self, tmp_path):
        with (
            patch.dict("sys.modules", {"cv2": None}),
            patch.object(vg, "_generate_with_ffmpeg", return_value=b"fb") as mock_ffmpeg,
        ):
            assert VideoThumbnailGenerator.generate(str(tmp_path / "v.mp4")) == b"fb"
        mock_ffmpeg.assert_called_once()

        broken_cv2 = MagicMock()
        broken_cv2.VideoCapture.side_effect = RuntimeError("cv2 exploded")
        with (
            patch.dict("sys.modules", {"cv2": broken_cv2}),
            patch.object(vg, "_generate_with_ffmpeg", return_value=b"fb2") as mock_ffmpeg,
        ):
            assert VideoThumbnailGenerator.generate(str(tmp_path / "v.mp4")) == b"fb2"
        mock_ffmpeg.assert_called_once()


class TestGenerateAtRatio:
    def test_generate_at_ratio_clamps_between_005_and_095(self, tmp_path):
        for ratio, expected_target in ((0.0, 5), (2.0, 95), ("bad", 50), (0.4, 40)):
            cv2, cap, _frame = _fake_cv2(frame_count=100)
            with (
                patch.dict("sys.modules", {"cv2": cv2}),
                patch.object(vg, "_encode_rgb_thumbnail", return_value=b"thumb"),
                patch.object(vg, "_generate_with_ffmpeg") as mock_ffmpeg,
            ):
                assert VideoThumbnailGenerator.generate_at_ratio(str(tmp_path / "v.mp4"), ratio) == b"thumb"
            cap.set.assert_called_once_with(cv2.CAP_PROP_POS_FRAMES, expected_target)
            mock_ffmpeg.assert_not_called()

    def test_generate_at_ratio_failures_always_fall_back_without_frame_zero_retry(self, tmp_path):
        local_source = str(tmp_path / "v.mp4")
        # Opened but frame_count <= 0
        cv2, cap, _frame = _fake_cv2(frame_count=0)
        with (
            patch.dict("sys.modules", {"cv2": cv2}),
            patch.object(vg, "_generate_with_ffmpeg", return_value=b"fb") as mock_ffmpeg,
        ):
            assert VideoThumbnailGenerator.generate_at_ratio(local_source, 0.5) == b"fb"
        cap.set.assert_not_called()
        cap.read.assert_not_called()
        mock_ffmpeg.assert_called_once_with(local_source, ratio=0.5, deadline=None)

        # HTTP sources bypass OpenCV and forward a bounded deadline to FFmpeg.
        cv2, cap, _frame = _fake_cv2(frame_count=100)
        cap.read.return_value = (False, None)
        before = time.monotonic()
        with (
            patch.dict("sys.modules", {"cv2": cv2}),
            patch.object(vg, "_generate_with_ffmpeg", return_value=None) as mock_ffmpeg,
        ):
            assert VideoThumbnailGenerator.generate_at_ratio("http://127.0.0.1:9000/stream/1", 0.7) is None
        after = time.monotonic()
        cv2.VideoCapture.assert_not_called()
        cap.set.assert_not_called()
        cap.read.assert_not_called()
        mock_ffmpeg.assert_called_once()
        assert mock_ffmpeg.call_args.args == ("http://127.0.0.1:9000/stream/1",)
        assert mock_ffmpeg.call_args.kwargs["ratio"] == 0.7
        deadline_arg = mock_ffmpeg.call_args.kwargs["deadline"]
        assert isinstance(deadline_arg, float)
        assert before + vg.HTTP_CAPTURE_TIMEOUT_SEC <= deadline_arg <= after + vg.HTTP_CAPTURE_TIMEOUT_SEC

        # cv2 unavailable on a local path still falls back to FFmpeg without a deadline.
        with (
            patch.dict("sys.modules", {"cv2": None}),
            patch.object(vg, "_generate_with_ffmpeg", return_value=b"local_thumb") as mock_ffmpeg,
        ):
            assert VideoThumbnailGenerator.generate_at_ratio(local_source, 9.0) == b"local_thumb"
        mock_ffmpeg.assert_called_once_with(local_source, ratio=0.95, deadline=None)

        # Uppercase HTTP:// URLs are treated as HTTP streams and never touch cv2.
        fake_cv2 = MagicMock()
        with (
            patch.dict("sys.modules", {"cv2": fake_cv2}),
            patch.object(vg, "_generate_with_ffmpeg", return_value=b"http_thumb") as mock_ffmpeg,
        ):
            assert VideoThumbnailGenerator.generate_at_ratio("HTTP://127.0.0.1:9000/stream/2", 9.0) == b"http_thumb"
        fake_cv2.VideoCapture.assert_not_called()
        mock_ffmpeg.assert_called_once()
        assert mock_ffmpeg.call_args.args == ("HTTP://127.0.0.1:9000/stream/2",)
        assert mock_ffmpeg.call_args.kwargs["ratio"] == 0.95
        assert isinstance(mock_ffmpeg.call_args.kwargs["deadline"], float)

    def test_generate_at_ratio_http_deadline_caps_probe_and_seeks(self, tmp_path):
        exe = tmp_path / "ffmpeg.exe"
        exe.write_bytes(b"")
        source = "HTTP://127.0.0.1:9000/stream/3"

        # Known duration uses shortened [target, "1"] seeks and caps timeout by remaining budget.
        with (
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(exe)),
            patch.object(vg, "_probe_duration_ffmpeg", return_value=10.0) as mock_probe,
            patch.object(vg, "_capture_ffmpeg_frame", side_effect=[None, b"jpeg"]) as mock_capture,
            patch.object(vg.time, "monotonic", return_value=100.0),
        ):
            assert VideoThumbnailGenerator.generate_at_ratio(source, 0.7, deadline=107.5) == b"jpeg"
        mock_probe.assert_called_once_with(source, str(exe), deadline=107.5)
        assert [c.args[2] for c in mock_capture.call_args_list] == ["7.00", "1"]
        assert [c.kwargs["timeout"] for c in mock_capture.call_args_list] == [7, 7]

        # Unknown duration uses ["1", "0"] fallback seeks with timeout capped at 12 seconds.
        with (
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(exe)),
            patch.object(vg, "_probe_duration_ffmpeg", return_value=None),
            patch.object(vg, "_capture_ffmpeg_frame", side_effect=[None, b"jpeg"]) as mock_capture,
            patch.object(vg.time, "monotonic", return_value=100.0),
        ):
            assert VideoThumbnailGenerator.generate_at_ratio(source, 0.7, deadline=120.0) == b"jpeg"
        assert [c.args[2] for c in mock_capture.call_args_list] == ["1", "0"]
        assert [c.kwargs["timeout"] for c in mock_capture.call_args_list] == [12, 12]

        # Expired budgets return None before any subprocess probe or capture is spawned.
        with (
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(exe)),
            patch.object(vg.subprocess, "run") as mock_run,
            patch.object(vg, "_capture_ffmpeg_frame") as mock_capture,
            patch.object(vg.time, "monotonic", return_value=100.0),
        ):
            assert VideoThumbnailGenerator.generate_at_ratio(source, 0.7, deadline=100.5) is None
        mock_run.assert_not_called()
        mock_capture.assert_not_called()


class TestAnimatedWebpEncoding:
    def test_encode_animated_webp_multi_and_single_frame(self):
        frames = [
            np.full((120, 400, 3), (255, 0, 0), dtype=np.uint8),
            np.full((120, 400, 3), (0, 255, 0), dtype=np.uint8),
        ]
        webp = vg._encode_animated_webp(frames, vg.PREVIEW_STRIP_MAX_WIDTH, 500)
        assert vg.PREVIEW_STRIP_MAX_WIDTH == 480
        assert vg.VIDEO_PREVIEW_SPEC_VERSION == 2
        assert webp[:4] == b"RIFF" and webp[8:12] == b"WEBP"
        with Image.open(io.BytesIO(webp)) as img:
            assert img.format == "WEBP"
            assert img.n_frames == 2
            assert img.width <= 480

        # Narrow frames (< 480px) must not be upscaled.
        narrow = [np.full((120, 320, 3), (10, 20, 30), dtype=np.uint8)]
        narrow_webp = vg._encode_animated_webp(narrow, vg.PREVIEW_STRIP_MAX_WIDTH, 500)
        with Image.open(io.BytesIO(narrow_webp)) as img:
            assert img.width == 320

        single = vg._encode_animated_webp([frames[0]])
        assert single[:4] == b"RIFF" and single[8:12] == b"WEBP"
        with Image.open(io.BytesIO(single)) as img:
            assert img.n_frames == 1

        assert vg._encode_animated_webp([]) is None

    def test_generate_with_ffmpeg_seek_sequences(self, tmp_path):
        exe = tmp_path / "ffmpeg.exe"
        exe.write_bytes(b"")
        source = str(tmp_path / "v.mp4")
        with (
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(exe)),
            patch.object(vg, "_probe_duration_ffmpeg", return_value=10.0),
            patch.object(vg, "_capture_ffmpeg_frame", side_effect=[None, b"jpeg"]) as mock_capture,
        ):
            assert vg._generate_with_ffmpeg(source, ratio=0.25) == b"jpeg"
        assert [c.args[2] for c in mock_capture.call_args_list] == ["2.50", "3"]

        with (
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(exe)),
            patch.object(vg, "_probe_duration_ffmpeg", return_value=None),
            patch.object(vg, "_capture_ffmpeg_frame", side_effect=[None, b"jpeg"]) as mock_capture,
        ):
            assert vg._generate_with_ffmpeg(source, ratio=0.25) == b"jpeg"
        assert [c.args[2] for c in mock_capture.call_args_list] == ["3", "1"]

        with (
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(exe)),
            patch.object(vg, "_capture_ffmpeg_frame", side_effect=[None, b"jpeg"]) as mock_capture,
        ):
            assert vg._generate_with_ffmpeg(source) == b"jpeg"
        assert [c.args[2] for c in mock_capture.call_args_list] == ["1", "0"]
        assert vg._generate_with_ffmpeg(source, ffmpeg_path=str(tmp_path / "missing.exe")) is None


class TestGenerateWithPreview:
    def test_real_mp4_returns_25_percent_jpeg_and_8_frame_webp(self, qapp, tmp_path):
        mp4 = _create_mp4(tmp_path, "preview_ok.mp4", frames=12, distinct=True)
        thumb, webp = VideoThumbnailGenerator.generate_with_preview(str(mp4))
        assert thumb and thumb[:4] == b"RIFF" and thumb[8:12] == b"WEBP"
        with Image.open(io.BytesIO(thumb)) as thumb_img:
            assert thumb_img.format == "WEBP"
        assert webp is not None and webp[:4] == b"RIFF" and webp[8:12] == b"WEBP"
        with Image.open(io.BytesIO(webp)) as img:
            assert img.format == "WEBP"
            assert img.n_frames == 8
            assert img.width <= 480

    def test_real_mp4_identical_frames_returns_thumb_and_none_webp(self, qapp, tmp_path):
        mp4 = _create_mp4(tmp_path, "static_frames.mp4", frames=12, distinct=False)
        thumb, webp = VideoThumbnailGenerator.generate_with_preview(str(mp4))
        assert thumb and thumb[:4] == b"RIFF" and thumb[8:12] == b"WEBP"
        assert webp is None

    def test_cv2_failure_falls_back_to_managed_ffmpeg_strip(self, qapp, tmp_path):
        exe = tmp_path / "ffmpeg.exe"
        exe.write_bytes(b"")
        source = str(tmp_path / "corrupt.mp4")
        jpeg_frames = [_jpeg_bytes(color=(i * 25, 255 - i * 25, i * 11)) for i in range(8)]

        with (
            patch.dict("sys.modules", {"cv2": None}),
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(exe)),
            patch.object(vg, "_generate_with_ffmpeg", return_value=b"thumbjpg"),
            patch.object(vg, "_probe_duration_ffmpeg", return_value=16.0),
            patch.object(vg, "_capture_ffmpeg_frame", side_effect=jpeg_frames) as mock_capture,
        ):
            thumb, webp = VideoThumbnailGenerator.generate_with_preview(source)

        assert thumb == b"thumbjpg"
        assert webp is not None and webp[:4] == b"RIFF" and webp[8:12] == b"WEBP"
        with Image.open(io.BytesIO(webp)) as img:
            assert img.n_frames == 8
            assert img.width <= 480
        assert mock_capture.call_count == 8
        assert mock_capture.call_args.kwargs["max_dim"] == 480
        assert mock_capture.call_args.kwargs["timeout"] == 15
        assert mock_capture.call_args_list[0].args[2] == "1.60"

    def test_http_url_fallback_uses_http_timeout_and_dedupes_identical_frames(self, tmp_path):
        exe = tmp_path / "ffmpeg.exe"
        exe.write_bytes(b"")
        source = "http://127.0.0.1:9876/stream/3?token=t"
        same_jpeg = _jpeg_bytes(color=(50, 60, 70))

        with (
            patch.dict("sys.modules", {"cv2": None}),
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(exe)),
            patch.object(vg, "_generate_with_ffmpeg", return_value=b"thumbjpg"),
            patch.object(vg, "_probe_duration_ffmpeg", return_value=8.0),
            patch.object(vg, "_capture_ffmpeg_frame", return_value=same_jpeg) as mock_capture,
        ):
            thumb, webp = VideoThumbnailGenerator.generate_with_preview(source)

        assert thumb == b"thumbjpg"
        assert webp is None
        assert mock_capture.call_args.kwargs["timeout"] == 20

        # Neither thumb nor strip decodable -> (None, None)
        with (
            patch.dict("sys.modules", {"cv2": None}),
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(exe)),
            patch.object(vg, "_generate_with_ffmpeg", return_value=None),
        ):
            assert VideoThumbnailGenerator.generate_with_preview(source) == (None, None)

        # Thumb present but managed FFmpeg executable missing -> (thumb, None)
        with (
            patch.dict("sys.modules", {"cv2": None}),
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(tmp_path / "missing.exe")),
            patch.object(vg, "_generate_with_ffmpeg", return_value=b"thumb_only") as mock_ffmpeg,
        ):
            assert VideoThumbnailGenerator.generate_with_preview(source) == (b"thumb_only", None)
        assert mock_ffmpeg.call_args.kwargs["ratio"] == 0.25

    def test_http_url_prefers_managed_ffmpeg_without_opencv(self, tmp_path):
        exe = tmp_path / "ffmpeg.exe"
        exe.write_bytes(b"")
        source = "http://127.0.0.1:9876/stream/42?token=tok"
        jpeg_frames = [_jpeg_bytes(color=(i * 30, 120, 255 - i * 30)) for i in range(4)]

        fake_cv2 = MagicMock()
        with (
            patch.dict("sys.modules", {"cv2": fake_cv2}),
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(exe)),
            patch.object(vg, "_generate_with_ffmpeg", return_value=b"http_thumb"),
            patch.object(vg, "_probe_duration_ffmpeg", return_value=10.0),
            patch.object(vg, "_capture_ffmpeg_frame", side_effect=jpeg_frames + [None] * 4),
        ):
            thumb, webp = VideoThumbnailGenerator.generate_with_preview(source)

        assert thumb == b"http_thumb"
        assert webp is not None and webp[:4] == b"RIFF" and webp[8:12] == b"WEBP"
        fake_cv2.VideoCapture.assert_not_called()

    def test_opencv_partial_decode_falls_back_to_ffmpeg_preserving_thumb(self, qapp, tmp_path):
        import numpy as np

        exe = tmp_path / "ffmpeg.exe"
        exe.write_bytes(b"")
        source = str(tmp_path / "partial.mp4")
        cover_frame = np.full((64, 64, 3), 120, dtype=np.uint8)
        fake_cap = MagicMock()
        fake_cap.isOpened.return_value = True
        fake_cap.get.return_value = 100
        # Primary frame succeeds, all preview seeks fail (< 2 decoded preview frames).
        fake_cap.read.side_effect = [(True, cover_frame)] + [(False, None)] * 8

        fake_cv2 = MagicMock()
        fake_cv2.VideoCapture.return_value = fake_cap
        fake_cv2.CAP_PROP_FRAME_COUNT = 7
        fake_cv2.CAP_PROP_POS_FRAMES = 1
        fake_cv2.COLOR_BGR2RGB = 4
        fake_cv2.cvtColor.side_effect = lambda arr, _code: arr

        jpeg_frames = [_jpeg_bytes(color=(i * 40, 60, 200 - i * 20)) for i in range(4)]
        with (
            patch.dict("sys.modules", {"cv2": fake_cv2}),
            patch.object(vg, "_resolve_managed_ffmpeg_exe", return_value=str(exe)),
            patch.object(vg, "_generate_with_ffmpeg") as mock_gen_thumb,
            patch.object(vg, "_probe_duration_ffmpeg", return_value=12.0),
            patch.object(vg, "_capture_ffmpeg_frame", side_effect=jpeg_frames + [None] * 4),
        ):
            thumb, webp = VideoThumbnailGenerator.generate_with_preview(source)

        assert thumb and thumb[:4] == b"RIFF" and thumb[8:12] == b"WEBP"
        assert webp is not None and webp[:4] == b"RIFF" and webp[8:12] == b"WEBP"
        mock_gen_thumb.assert_not_called()

    def test_generate_preview_strip_ffmpeg_probes_duration_only_once(self, tmp_path):
        exe = tmp_path / "ffmpeg.exe"
        exe.write_bytes(b"")
        source = "http://127.0.0.1:55757/stream/113?token=SECRET_TOK&readahead=0&background=1"
        jpeg_frames = [_jpeg_bytes(color=(i * 25, 100, 200 - i * 20)) for i in range(9)]

        with (
            patch.object(vg, "_probe_duration_ffmpeg", return_value=20.0) as mock_probe,
            patch.object(vg, "_capture_ffmpeg_frame", side_effect=jpeg_frames),
        ):
            thumb, webp = vg._generate_preview_strip_ffmpeg(source, exe=str(exe))

        assert thumb == jpeg_frames[0]
        assert webp is not None and webp[:4] == b"RIFF" and webp[8:12] == b"WEBP"
        assert mock_probe.call_count == 1

        # When duration probe returns None, preview strip generation must not re-probe.
        with (
            patch.object(vg, "_probe_duration_ffmpeg", return_value=None) as mock_probe_none,
            patch.object(vg, "_capture_ffmpeg_frame", return_value=jpeg_frames[0]),
        ):
            thumb_none, webp_none = vg._generate_preview_strip_ffmpeg(source, exe=str(exe))

        assert thumb_none == jpeg_frames[0]
        assert webp_none is None
        assert mock_probe_none.call_count == 1

    def test_ffmpeg_timeout_and_probe_logs_redact_session_token(self, tmp_path, caplog):
        import logging
        import subprocess

        exe = tmp_path / "ffmpeg.exe"
        exe.write_bytes(b"")
        source = "http://127.0.0.1:55757/stream/113?token=SECRET_TOK&readahead=0"

        with (
            caplog.at_level(logging.DEBUG, logger=vg.__name__),
            patch.object(vg.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="ffmpeg", timeout=1)),
            patch.object(vg, "_resolve_managed_ffprobe_exe", return_value=str(exe)),
        ):
            assert vg._capture_ffmpeg_frame(source, str(exe), "1", 400, 1) is None
            assert vg._probe_duration_ffmpeg(source, str(exe)) is None

        expected_redacted = "http://127.0.0.1:55757/stream/113?token=***&readahead=0"
        assert any(expected_redacted in r.getMessage() for r in caplog.records)
        assert all("SECRET_TOK" not in r.getMessage() for r in caplog.records)
        assert vg._redact_source_for_log(r"C:\videos\sample.mp4") == r"C:\videos\sample.mp4"
        assert (
            vg._redact_source_for_log("http://127.0.0.1:9/stream/1?TOKEN=UP&background=1")
            == "http://127.0.0.1:9/stream/1?TOKEN=***&background=1"
        )
