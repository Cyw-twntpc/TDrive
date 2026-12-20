import logging
import os
import subprocess
from pathlib import Path
from typing import Optional

from PySide6.QtGui import QImage

from core_app.application.file_system.thumbnail.image_generator import ImageThumbnailGenerator

logger = logging.getLogger(__name__)


def _resolve_managed_ffmpeg_exe() -> Optional[str]:
    """Locate TDrive-managed ffmpeg.exe without falling back to system PATH."""
    try:
        from core_app.application.system.vendor_manager import VendorComponentManager

        comp_dir = VendorComponentManager().get_component_path("ffmpeg")
        if comp_dir:
            for candidate in (Path(comp_dir) / "ffmpeg.exe", Path(comp_dir) / "bin" / "ffmpeg.exe"):
                if candidate.is_file():
                    return str(candidate)
    except Exception as exc:
        logger.debug("Managed FFmpeg lookup unavailable: %s", exc)
    return None


def _encode_rgb_frame_fallback(rgb_frame) -> Optional[bytes]:
    """Fallback JPEG thumbnail encoder using Pillow when Qt QImage encoding returns None."""
    try:
        import io
        from PIL import Image

        with Image.fromarray(rgb_frame, mode="RGB") as img:
            img.thumbnail((400, 400), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=80, optimize=True)
            data = out.getvalue()
            return data if data else None
    except Exception as exc:
        logger.warning("Pillow video thumbnail fallback failed: %s", exc)
        return None


def _generate_with_ffmpeg(file_path: str, ffmpeg_path: Optional[str] = None) -> Optional[bytes]:
    """Extract a 400px JPEG thumbnail using managed FFmpeg when OpenCV cannot decode the video."""
    exe = ffmpeg_path or _resolve_managed_ffmpeg_exe()
    if not exe or not os.path.isfile(exe):
        return None

    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    for seek_sec in ("1", "0"):
        cmd = [
            str(exe),
            "-hide_banner",
            "-loglevel", "error",
            "-ss", seek_sec,
            "-i", str(file_path),
            "-frames:v", "1",
            "-vf", "scale='min(400,iw)':'min(400,ih)':force_original_aspect_ratio=decrease",
            "-f", "image2pipe",
            "-vcodec", "mjpeg",
            "pipe:1",
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=15,
                check=False,
                creationflags=creationflags,
            )
            if proc.returncode == 0 and proc.stdout and proc.stdout.startswith(b"\xff\xd8"):
                return proc.stdout
        except subprocess.TimeoutExpired:
            logger.warning("FFmpeg thumbnail extraction timed out for %s (ss=%s)", file_path, seek_sec)
        except Exception as exc:
            logger.warning("FFmpeg thumbnail extraction failed for %s: %s", file_path, exc)
            return None
    return None


class VideoThumbnailGenerator:
    """
    Extracts a single frame from a video file and generates a 400px JPG thumbnail.
    Uses OpenCV for primary frame capture with Pillow and managed FFmpeg fallbacks.
    """

    @staticmethod
    def generate(file_path: str) -> Optional[bytes]:
        """
        Captures a frame at 10% position of the video and returns a 400px JPG thumbnail.
        Falls back to managed FFmpeg (when available) if OpenCV cannot decode the file.
        """
        cv2_reason: Optional[str] = None
        try:
            import cv2

            cap = cv2.VideoCapture(file_path)
            ret = False
            frame = None
            try:
                if not cap.isOpened():
                    cv2_reason = "VideoCapture failed to open"
                else:
                    frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                    target_frame = max(0, int(frame_count * 0.1)) if frame_count > 0 else 30

                    cap.set(cv2.CAP_PROP_POS_FRAMES, target_frame)
                    ret, frame = cap.read()
                    if not ret:
                        cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                        ret, frame = cap.read()
                    if not ret or frame is None:
                        cv2_reason = "Failed to decode frame"
            finally:
                cap.release()

            if ret and frame is not None:
                rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                h, w, ch = rgb_frame.shape
                bytes_per_line = ch * w
                # Detach QImage from the OpenCV numpy buffer via .copy() before scaling/saving.
                qimg = QImage(rgb_frame.data, w, h, bytes_per_line, QImage.Format_RGB888).copy()
                thumb_bytes = ImageThumbnailGenerator._generate_thumbnail(qimg)
                if thumb_bytes:
                    return thumb_bytes
                logger.warning("QImage thumbnail encode returned empty for %s; trying Pillow fallback.", file_path)
                fallback_bytes = _encode_rgb_frame_fallback(rgb_frame)
                if fallback_bytes:
                    return fallback_bytes
                cv2_reason = "Failed to encode captured frame"

        except ImportError:
            cv2_reason = "OpenCV (cv2) not installed"
        except Exception as e:
            cv2_reason = f"OpenCV error: {e}"
            logger.error(f"Error generating video thumbnail for {file_path}: {e}", exc_info=True)

        if cv2_reason:
            logger.warning("Video thumbnail OpenCV path failed for %s (%s); trying managed FFmpeg fallback.", file_path, cv2_reason)
            return _generate_with_ffmpeg(file_path)
        return None
