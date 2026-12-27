"""
Tests for ImageThumbnailGenerator and VideoThumbnailGenerator.

Covers: real image generation, resize logic, corrupted files, cv2 fallback.
Source: core_app/application/file_system/thumbnail/image_generator.py
Source: core_app/application/file_system/thumbnail/video_generator.py
"""

import pytest
from unittest.mock import patch, MagicMock
from PySide6.QtGui import QImage

from core_app.application.file_system.thumbnail.image_generator import ImageThumbnailGenerator
from core_app.application.file_system.thumbnail.video_generator import VideoThumbnailGenerator


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _create_test_image(tmp_path, width=100, height=100, name="test.png"):
    """Create a simple solid-color PNG image and return its path."""
    img = QImage(width, height, QImage.Format_RGB888)
    img.fill(0xFF0000)  # red
    path = str(tmp_path / name)
    img.save(path, "PNG")
    return path


def _create_large_image(tmp_path, width=800, height=600, name="large.png"):
    """Create an image larger than 400px threshold."""
    return _create_test_image(tmp_path, width, height, name)


# ─── Tests: ImageThumbnailGenerator ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_image_small_no_resize(qapp, tmp_path):
    """Small image (<400px) should be returned as-is without scaling."""
    path = _create_test_image(tmp_path, width=100, height=100, name="small.png")

    result = ImageThumbnailGenerator.generate(path)

    assert result is not None
    assert isinstance(result, bytes)
    assert len(result) > 0


@pytest.mark.asyncio
async def test_image_large_resized(qapp, tmp_path):
    """Large image (>400px) should be scaled down within 400x400 bounds."""
    path = _create_large_image(tmp_path, width=800, height=600, name="big.png")

    result = ImageThumbnailGenerator.generate(path)

    assert result is not None
    # Verify it's valid WebP bytes by re-reading dimensions
    assert result[:4] == b"RIFF" and result[8:12] == b"WEBP"
    img = QImage()
    img.loadFromData(result, "WEBP")
    assert not img.isNull()
    assert img.width() <= 400
    assert img.height() <= 400


@pytest.mark.asyncio
async def test_image_corrupted_returns_none(qapp, tmp_path):
    """Corrupted image file should return None."""
    bad_path = str(tmp_path / "corrupt.png")
    with open(bad_path, "wb") as f:
        f.write(b"not an image at all")

    result = ImageThumbnailGenerator.generate(bad_path)
    assert result is None


@pytest.mark.asyncio
async def test_image_nonexistent_returns_none(qapp):
    """Non-existent file should return None."""
    result = ImageThumbnailGenerator.generate("/nonexistent/path/image.png")
    assert result is None


@pytest.mark.asyncio
async def test_qimage_to_bytes_produces_valid_jpeg(qapp):
    """_qimage_to_bytes should produce valid JPEG data."""
    img = QImage(50, 50, QImage.Format_RGB888)
    img.fill(0x00FF00)

    result = ImageThumbnailGenerator._qimage_to_bytes(img, "JPG", quality=80)

    assert isinstance(result, bytes)
    assert len(result) > 0
    # Re-load to verify it's valid JPEG
    loaded = QImage()
    loaded.loadFromData(result, "JPG")
    assert not loaded.isNull()


# ─── Tests: VideoThumbnailGenerator ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_video_mock_cv2_success(qapp, tmp_path):
    """Mock cv2 reading a frame → should return thumbnail bytes."""
    import numpy as np

    fake_frame = np.zeros((100, 100, 3), dtype=np.uint8)
    fake_frame[:, :, 0] = 255  # red channel

    mock_cap = MagicMock()
    mock_cap.isOpened.return_value = True
    mock_cap.get.return_value = 100  # frame_count
    mock_cap.read.return_value = (True, fake_frame)

    mock_cv2 = MagicMock()
    mock_cv2.VideoCapture.return_value = mock_cap
    mock_cv2.CAP_PROP_FRAME_COUNT = 7
    mock_cv2.CAP_PROP_POS_FRAMES = 1
    mock_cv2.COLOR_BGR2RGB = 4

    def fake_cvtColor(frame, code):
        return frame[:, :, ::-1].copy()  # BGR→RGB, make C-contiguous

    mock_cv2.cvtColor = fake_cvtColor

    with patch.dict("sys.modules", {"cv2": mock_cv2}):
        result = VideoThumbnailGenerator.generate(str(tmp_path / "video.mp4"))

    assert result is not None
    assert isinstance(result, bytes)
    assert len(result) > 0


@pytest.mark.asyncio
async def test_video_cv2_not_installed_returns_none(qapp, tmp_path):
    """If cv2 import fails → return None."""
    with patch.dict("sys.modules", {"cv2": None}):
        # Force ImportError on import cv2 inside generate()
        with patch("builtins.__import__", side_effect=ImportError("no cv2")):
            result = VideoThumbnailGenerator.generate(str(tmp_path / "video.mp4"))

    assert result is None


@pytest.mark.asyncio
async def test_video_capture_not_opened_returns_none(qapp, tmp_path):
    """cv2.VideoCapture.isOpened() = False → return None."""
    mock_cap = MagicMock()
    mock_cap.isOpened.return_value = False

    mock_cv2 = MagicMock()
    mock_cv2.VideoCapture.return_value = mock_cap

    with patch.dict("sys.modules", {"cv2": mock_cv2}):
        result = VideoThumbnailGenerator.generate(str(tmp_path / "video.mp4"))

    assert result is None


@pytest.mark.asyncio
async def test_video_frame_read_fallback_to_zero(qapp, tmp_path):
    """First frame read fails → fallback to frame 0."""
    import numpy as np

    fake_frame = np.zeros((80, 80, 3), dtype=np.uint8)

    mock_cap = MagicMock()
    mock_cap.isOpened.return_value = True
    mock_cap.get.return_value = 50
    mock_cap.CAP_PROP_FRAME_COUNT = 7
    mock_cap.CAP_PROP_POS_FRAMES = 1

    # First read (at 10%) fails, second read (at 0) succeeds
    mock_cap.read.side_effect = [(False, None), (True, fake_frame)]

    mock_cv2 = MagicMock()
    mock_cv2.VideoCapture.return_value = mock_cap
    mock_cv2.CAP_PROP_FRAME_COUNT = 7
    mock_cv2.CAP_PROP_POS_FRAMES = 1
    mock_cv2.COLOR_BGR2RGB = 4
    mock_cv2.cvtColor = lambda frame, code: frame[:, :, ::-1].copy()

    with patch.dict("sys.modules", {"cv2": mock_cv2}):
        result = VideoThumbnailGenerator.generate(str(tmp_path / "video.mp4"))

    assert result is not None
    # Should have tried frame 0 after failure
    assert mock_cap.set.call_count >= 1


@pytest.mark.asyncio
async def test_video_both_reads_fail_returns_none(qapp, tmp_path):
    """Both frame reads fail → return None."""
    mock_cap = MagicMock()
    mock_cap.isOpened.return_value = True
    mock_cap.get.return_value = 50
    mock_cap.read.return_value = (False, None)

    mock_cv2 = MagicMock()
    mock_cv2.VideoCapture.return_value = mock_cap
    mock_cv2.CAP_PROP_FRAME_COUNT = 7
    mock_cv2.CAP_PROP_POS_FRAMES = 1

    with patch.dict("sys.modules", {"cv2": mock_cv2}):
        result = VideoThumbnailGenerator.generate(str(tmp_path / "video.mp4"))

    assert result is None
