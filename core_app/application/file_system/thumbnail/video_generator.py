import io
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Optional

from PySide6.QtGui import QImage

from core_app.application.file_system.thumbnail.image_generator import ImageThumbnailGenerator

logger = logging.getLogger(__name__)

# Default capture timestamp ratio for static video thumbnails (replaces legacy 10% position).
DEFAULT_THUMB_RATIO: float = 0.25
# Sampling ratios for the 8-frame Animated WebP grid hover preview strip.
PREVIEW_STRIP_RATIOS: tuple[float, ...] = (0.10, 0.22, 0.34, 0.46, 0.58, 0.70, 0.82, 0.94)
PREVIEW_STRIP_MAX_WIDTH: int = 480
PREVIEW_STRIP_FRAME_MS: int = 500
# Spec version stored in files.preview_ver for 480px Animated WebP video previews.
VIDEO_PREVIEW_SPEC_VERSION: int = 2
# Hard wall-clock budget for manually refreshing an HTTP stream thumbnail.
HTTP_CAPTURE_TIMEOUT_SEC: float = 35.0

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_TOKEN_QUERY_RE = re.compile(r"([?&]token=)[^&\s]+", re.IGNORECASE)


def _is_http_source(source: str) -> bool:
    """Return True when the media source is a localhost HTTP stream URL."""
    lowered = str(source or "").lower()
    return lowered.startswith("http://") or lowered.startswith("https://")


def _redact_source_for_log(source: str) -> str:
    """Mask session token query parameters before emitting media sources in logs."""
    return _TOKEN_QUERY_RE.sub(r"\1***", str(source or ""))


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


def _resolve_managed_ffprobe_exe(ffmpeg_exe: str) -> Optional[str]:
    """Locate the managed ffprobe executable sibling of ffmpeg.exe."""
    try:
        base = Path(ffmpeg_exe)
        for name in ("ffprobe.exe", "ffprobe"):
            candidate = base.with_name(name)
            if candidate.is_file():
                return str(candidate)
    except Exception as exc:
        logger.debug("Managed FFprobe lookup unavailable: %s", exc)
    return None


def _encode_rgb_frame_fallback(rgb_frame) -> Optional[bytes]:
    """Fallback WebP thumbnail encoder using Pillow when Qt QImage encoding returns None."""
    try:
        from PIL import Image

        with Image.fromarray(rgb_frame, mode="RGB") as img:
            img.thumbnail((400, 400), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="WEBP", quality=75, method=4)
            data = out.getvalue()
            return data if data else None
    except Exception as exc:
        logger.warning("Pillow video thumbnail fallback failed: %s", exc)
        return None


def _encode_rgb_thumbnail(rgb_frame) -> Optional[bytes]:
    """Encode an RGB numpy frame into a 400px WebP thumbnail using QImage with Pillow fallback."""
    h, w, ch = rgb_frame.shape
    bytes_per_line = ch * w
    # Detach QImage from the OpenCV numpy buffer via .copy() before scaling/saving.
    qimg = QImage(rgb_frame.data, w, h, bytes_per_line, QImage.Format.Format_RGB888).copy()
    thumb_bytes = ImageThumbnailGenerator._generate_thumbnail(qimg)
    if thumb_bytes:
        return thumb_bytes
    return _encode_rgb_frame_fallback(rgb_frame)


def _downscale_rgb_frame_to_pil(rgb_frame, max_width: int):
    """Convert an RGB numpy frame into a Pillow image downscaled to max_width with LANCZOS."""
    try:
        from PIL import Image

        img = Image.fromarray(rgb_frame, mode="RGB")
        if img.width > max_width:
            new_height = max(1, int(round(img.height * (max_width / float(img.width)))))
            img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)
        return img
    except Exception as exc:
        logger.debug("Failed downscaling preview strip frame: %s", exc)
        return None


def _jpeg_bytes_to_pil_frame(jpeg_bytes: bytes, max_width: int):
    """Decode FFmpeg MJPEG bytes into a downscaled Pillow RGB frame."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            rgb = img.convert("RGB")
            if rgb.width > max_width:
                new_height = max(1, int(round(rgb.height * (max_width / float(rgb.width)))))
                rgb = rgb.resize((max_width, new_height), Image.Resampling.LANCZOS)
            return rgb.copy()
    except Exception as exc:
        logger.debug("Failed decoding FFmpeg preview strip frame: %s", exc)
        return None


def _encode_animated_webp(rgb_frames: list, max_width: int = PREVIEW_STRIP_MAX_WIDTH, frame_duration_ms: int = PREVIEW_STRIP_FRAME_MS) -> Optional[bytes]:
    """Encode a list of RGB frames (numpy arrays or Pillow images) into an infinite-loop Animated WebP."""
    if not rgb_frames:
        return None
    try:
        from PIL import Image

        pil_frames = []
        for frame in rgb_frames:
            if isinstance(frame, Image.Image):
                img = frame.convert("RGB")
            else:
                img = Image.fromarray(frame, mode="RGB")
            if img.width > max_width:
                new_height = max(1, int(round(img.height * (max_width / float(img.width)))))
                img = img.resize((max_width, new_height), Image.Resampling.LANCZOS)
            pil_frames.append(img)
        if not pil_frames:
            return None
        out = io.BytesIO()
        first = pil_frames[0]
        rest = pil_frames[1:]
        if rest:
            first.save(
                out,
                format="WEBP",
                save_all=True,
                append_images=rest,
                duration=frame_duration_ms,
                loop=0,
                quality=75,
                method=4,
            )
        else:
            first.save(out, format="WEBP", quality=75, method=4)
        data = out.getvalue()
        return data if data else None
    except Exception as exc:
        logger.warning("Animated WebP preview encoding failed: %s", exc)
        return None


def _convert_jpeg_bytes_to_webp(jpeg_bytes: bytes) -> Optional[bytes]:
    """Transcode an FFmpeg MJPEG frame into a 400px-class WebP thumbnail."""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(jpeg_bytes)) as img:
            rgb = img.convert("RGB")
            out = io.BytesIO()
            rgb.save(out, format="WEBP", quality=75, method=4)
            data = out.getvalue()
            return data if data else None
    except Exception as exc:
        logger.debug("FFmpeg frame WebP transcode failed: %s", exc)
        return None


def _capture_ffmpeg_frame(source: str, exe: str, seek_sec: str, max_dim: int, timeout: int) -> Optional[bytes]:
    """Extract a single frame with managed FFmpeg and return WebP thumbnail bytes."""
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    cmd = [
        str(exe),
        "-hide_banner",
        "-loglevel", "error",
        "-ss", str(seek_sec),
        "-i", str(source),
        "-frames:v", "1",
        "-vf", f"scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease",
        "-f", "image2pipe",
        "-vcodec", "mjpeg",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=timeout,
            check=False,
            creationflags=creationflags,
        )
        if proc.returncode == 0 and proc.stdout and proc.stdout.startswith(b"\xff\xd8"):
            return _convert_jpeg_bytes_to_webp(proc.stdout)
    except subprocess.TimeoutExpired:
        logger.warning(
            "FFmpeg thumbnail extraction timed out for %s (ss=%s)",
            _redact_source_for_log(source),
            seek_sec,
        )
    except Exception as exc:
        logger.warning(
            "FFmpeg thumbnail extraction failed for %s: %s",
            _redact_source_for_log(source),
            exc,
        )
    return None


def _probe_duration_ffmpeg(source: str, exe: str, deadline: Optional[float] = None) -> Optional[float]:
    """Probe media duration in seconds using managed ffprobe or FFmpeg stderr output."""
    if not exe or not os.path.isfile(exe):
        return None
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 1.0:
            return None
        timeout = max(1, min(12, int(remaining)))
    else:
        timeout = 20 if _is_http_source(source) else 15

    ffprobe_exe = _resolve_managed_ffprobe_exe(exe)
    if ffprobe_exe:
        try:
            proc = subprocess.run(
                [
                    str(ffprobe_exe),
                    "-v", "error",
                    "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1",
                    str(source),
                ],
                capture_output=True,
                timeout=timeout,
                check=False,
                creationflags=creationflags,
            )
            if proc.returncode == 0 and proc.stdout:
                for line in proc.stdout.decode("utf-8", errors="ignore").splitlines():
                    text = line.strip()
                    if not text or text.upper() == "N/A":
                        continue
                    try:
                        duration = float(text)
                    except ValueError:
                        continue
                    if duration > 0:
                        return duration
        except subprocess.TimeoutExpired:
            logger.debug("FFprobe duration probe timed out for %s", _redact_source_for_log(source))
        except Exception as exc:
            logger.debug(
                "FFprobe duration probe failed for %s: %s",
                _redact_source_for_log(source),
                exc,
            )

    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 1.0:
            return None
        timeout = max(1, min(12, int(remaining)))

    try:
        proc = subprocess.run(
            [str(exe), "-hide_banner", "-i", str(source)],
            capture_output=True,
            timeout=timeout,
            check=False,
            creationflags=creationflags,
        )
        stderr_text = proc.stderr.decode("utf-8", errors="ignore") if proc.stderr else ""
        match = _DURATION_RE.search(stderr_text)
        if match:
            hours = int(match.group(1))
            minutes = int(match.group(2))
            seconds = float(match.group(3))
            duration = hours * 3600 + minutes * 60 + seconds
            if duration > 0:
                return duration
    except subprocess.TimeoutExpired:
        logger.debug("FFmpeg duration probe timed out for %s", _redact_source_for_log(source))
    except Exception as exc:
        logger.debug(
            "FFmpeg duration probe failed for %s: %s",
            _redact_source_for_log(source),
            exc,
        )
    return None


def _generate_with_ffmpeg(
    file_path: str,
    ffmpeg_path: Optional[str] = None,
    ratio: Optional[float] = None,
    deadline: Optional[float] = None,
    _probed_duration_out: Optional[list[Optional[float]]] = None,
) -> Optional[bytes]:
    """Extract a 400px WebP thumbnail using managed FFmpeg when OpenCV cannot decode the video."""
    exe = ffmpeg_path or _resolve_managed_ffmpeg_exe()
    if not exe or not os.path.isfile(exe):
        return None

    if deadline is not None:
        seeks = ["1", "0"]
        if ratio is not None:
            clamped_ratio = max(0.0, min(0.99, float(ratio)))
            duration = _probe_duration_ffmpeg(file_path, exe, deadline=deadline)
            if _probed_duration_out is not None:
                _probed_duration_out.append(duration)
            if duration and duration > 0:
                seeks = [f"{duration * clamped_ratio:.2f}", "1"]
        for seek_sec in seeks:
            remaining = deadline - time.monotonic()
            if remaining <= 1.0:
                break
            timeout = max(1, min(12, int(remaining)))
            frame_bytes = _capture_ffmpeg_frame(file_path, exe, seek_sec, max_dim=400, timeout=timeout)
            if frame_bytes:
                return frame_bytes
        return None

    seeks = ["1", "0"]
    if ratio is not None:
        clamped_ratio = max(0.0, min(0.99, float(ratio)))
        duration = _probe_duration_ffmpeg(file_path, exe, deadline=deadline)
        if _probed_duration_out is not None:
            _probed_duration_out.append(duration)
        if duration and duration > 0:
            seeks = [f"{duration * clamped_ratio:.2f}", "3", "1", "0"]
        else:
            seeks = ["3", "1", "0"]

    timeout = 20 if _is_http_source(file_path) else 15
    for seek_sec in seeks:
        frame_bytes = _capture_ffmpeg_frame(file_path, exe, seek_sec, max_dim=400, timeout=timeout)
        if frame_bytes:
            return frame_bytes
    return None


def _generate_preview_strip_ffmpeg(
    file_path: str,
    exe: Optional[str] = None,
    existing_thumb: Optional[bytes] = None,
) -> tuple[Optional[bytes], Optional[bytes]]:
    """Extract a 25% cover thumbnail (when missing) and an Animated WebP strip via managed FFmpeg."""
    ffmpeg_exe = exe if exe is not None else _resolve_managed_ffmpeg_exe()
    probed_duration: list[Optional[float]] = []
    thumb_bytes = existing_thumb
    if thumb_bytes is None:
        thumb_bytes = _generate_with_ffmpeg(
            file_path,
            ffmpeg_path=ffmpeg_exe,
            ratio=DEFAULT_THUMB_RATIO,
            _probed_duration_out=probed_duration,
        )
    if not thumb_bytes or not ffmpeg_exe or not os.path.isfile(ffmpeg_exe):
        return thumb_bytes, None

    preview_webp = None
    try:
        duration = (
            probed_duration[0]
            if probed_duration
            else _probe_duration_ffmpeg(file_path, ffmpeg_exe)
        )
        if duration and duration > 0:
            frames: list = []
            seen_digests = set()
            timeout = 20 if _is_http_source(file_path) else 15
            for ratio in PREVIEW_STRIP_RATIOS:
                seek_sec = f"{duration * ratio:.2f}"
                jpeg_bytes = _capture_ffmpeg_frame(
                    file_path, ffmpeg_exe, seek_sec, max_dim=PREVIEW_STRIP_MAX_WIDTH, timeout=timeout
                )
                if not jpeg_bytes:
                    continue
                pil_img = _jpeg_bytes_to_pil_frame(jpeg_bytes, PREVIEW_STRIP_MAX_WIDTH)
                if pil_img is None:
                    continue
                digest = pil_img.tobytes()
                if digest in seen_digests:
                    continue
                seen_digests.add(digest)
                frames.append(pil_img)
            if len(frames) >= 2:
                preview_webp = _encode_animated_webp(frames, PREVIEW_STRIP_MAX_WIDTH, PREVIEW_STRIP_FRAME_MS)
    except Exception as exc:
        logger.warning(
            "FFmpeg Animated WebP preview generation failed for %s: %s",
            _redact_source_for_log(file_path),
            exc,
        )
        preview_webp = None
    return thumb_bytes, preview_webp


class VideoThumbnailGenerator:
    """
    Extracts a single frame from a video file and generates a 400px JPG thumbnail.
    Uses OpenCV for primary frame capture with Pillow and managed FFmpeg fallbacks.
    """

    @staticmethod
    def generate(file_path: str, ratio: float = DEFAULT_THUMB_RATIO) -> Optional[bytes]:
        """
        Captures a frame at ``ratio`` position of the video and returns a 400px JPG thumbnail.
        Falls back to frame 0 and then managed FFmpeg (when available) if OpenCV cannot decode.
        """
        try:
            clamped_ratio = max(0.0, min(0.99, float(ratio)))
        except (TypeError, ValueError):
            clamped_ratio = DEFAULT_THUMB_RATIO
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
                    if frame_count > 0:
                        target_frame = max(0, int(frame_count * clamped_ratio))
                        target_frame = min(target_frame, max(0, frame_count - 1))
                    else:
                        target_frame = 75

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
                thumb_bytes = _encode_rgb_thumbnail(rgb_frame)
                if thumb_bytes:
                    return thumb_bytes
                logger.warning(
                    "QImage thumbnail encode returned empty for %s; trying Pillow fallback.",
                    _redact_source_for_log(file_path),
                )
                cv2_reason = "Failed to encode captured frame"

        except ImportError:
            cv2_reason = "OpenCV (cv2) not installed"
        except Exception as e:
            cv2_reason = f"OpenCV error: {e}"
            logger.error(
                f"Error generating video thumbnail for {_redact_source_for_log(file_path)}: {e}",
                exc_info=True,
            )

        if cv2_reason:
            logger.warning(
                "Video thumbnail OpenCV path failed for %s (%s); trying managed FFmpeg fallback.",
                _redact_source_for_log(file_path),
                cv2_reason,
            )
            return _generate_with_ffmpeg(file_path, ratio=clamped_ratio)
        return None

    @staticmethod
    def generate_at_ratio(source: str, ratio: float, deadline: Optional[float] = None) -> Optional[bytes]:
        """Capture a 400px JPEG thumbnail from a local path or HTTP stream at the given ratio."""
        try:
            clamped_ratio = max(0.05, min(0.95, float(ratio)))
        except (TypeError, ValueError):
            clamped_ratio = 0.5
        if _is_http_source(source):
            effective_deadline = deadline if deadline is not None else time.monotonic() + HTTP_CAPTURE_TIMEOUT_SEC
            return _generate_with_ffmpeg(source, ratio=clamped_ratio, deadline=effective_deadline)
        cv2_reason: Optional[str] = None
        try:
            import cv2

            cap = cv2.VideoCapture(source)
            ret = False
            frame = None
            try:
                if not cap.isOpened():
                    cv2_reason = "VideoCapture failed to open"
                else:
                    frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                    if frame_count <= 0:
                        cv2_reason = "Frame count unavailable"
                    else:
                        target_frame = max(0, int(frame_count * clamped_ratio))
                        target_frame = min(target_frame, max(0, frame_count - 1))
                        cap.set(cv2.CAP_PROP_POS_FRAMES, target_frame)
                        ret, frame = cap.read()
                        if not ret or frame is None:
                            cv2_reason = "Failed to decode frame"
            finally:
                cap.release()

            if ret and frame is not None:
                rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                thumb_bytes = _encode_rgb_thumbnail(rgb_frame)
                if thumb_bytes:
                    return thumb_bytes
                cv2_reason = "Failed to encode captured frame"
        except ImportError:
            cv2_reason = "OpenCV (cv2) not installed"
        except Exception as e:
            cv2_reason = f"OpenCV error: {e}"
            logger.debug(
                "Error capturing video thumbnail at ratio for %s: %s",
                _redact_source_for_log(source),
                e,
            )

        if cv2_reason:
            logger.warning(
                "Video thumbnail OpenCV capture at ratio failed for %s (%s); trying managed FFmpeg fallback.",
                _redact_source_for_log(source),
                cv2_reason,
            )
        return _generate_with_ffmpeg(source, ratio=clamped_ratio, deadline=deadline)

    @staticmethod
    def generate_with_preview(file_path: str) -> tuple[Optional[bytes], Optional[bytes]]:
        """Generate both a 25% static JPEG thumbnail and an 8-frame Animated WebP preview strip.

        Accepts a local file path or a localhost HTTP stream URL. Uses managed FFmpeg directly for
        HTTP sources (avoiding OpenCV WMFSDK linear-download stalls) and falls back to FFmpeg when
        OpenCV cannot decode at least two preview frames.
        """
        if _is_http_source(file_path):
            exe = _resolve_managed_ffmpeg_exe()
            if exe and os.path.isfile(exe):
                return _generate_preview_strip_ffmpeg(file_path, exe=exe)

        thumb_bytes: Optional[bytes] = None
        preview_frames: list = []
        decoded_preview_count = 0

        try:
            import cv2

            cap = cv2.VideoCapture(file_path)
            try:
                if cap.isOpened():
                    frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
                    if frame_count > 0:
                        max_index = max(0, frame_count - 1)
                        target_frame = min(max(0, int(frame_count * DEFAULT_THUMB_RATIO)), max_index)
                        cap.set(cv2.CAP_PROP_POS_FRAMES, target_frame)
                        ret, frame = cap.read()
                        if not ret or frame is None:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                            ret, frame = cap.read()
                        if ret and frame is not None:
                            rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
                            thumb_bytes = _encode_rgb_thumbnail(rgb_frame)
                        if thumb_bytes:
                            seen_indices = set()
                            seen_digests = set()
                            for ratio in PREVIEW_STRIP_RATIOS:
                                idx = min(max(0, int(frame_count * ratio)), max_index)
                                if idx in seen_indices:
                                    continue
                                seen_indices.add(idx)
                                cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                                p_ret, p_frame = cap.read()
                                if not p_ret or p_frame is None:
                                    continue
                                p_rgb = cv2.cvtColor(p_frame, cv2.COLOR_BGR2RGB)
                                pil_img = _downscale_rgb_frame_to_pil(p_rgb, PREVIEW_STRIP_MAX_WIDTH)
                                if pil_img is None:
                                    continue
                                decoded_preview_count += 1
                                digest = pil_img.tobytes()
                                if digest in seen_digests:
                                    continue
                                seen_digests.add(digest)
                                preview_frames.append(pil_img)
                        else:
                            logger.debug(
                                "OpenCV could not extract a primary frame from %s.",
                                _redact_source_for_log(file_path),
                            )
                    else:
                        logger.debug(
                            "OpenCV frame count unavailable for %s.",
                            _redact_source_for_log(file_path),
                        )
                else:
                    logger.debug(
                        "OpenCV could not open %s for preview generation.",
                        _redact_source_for_log(file_path),
                    )
            finally:
                cap.release()
        except ImportError:
            logger.debug("OpenCV unavailable for generate_with_preview; trying managed FFmpeg fallback.")
        except Exception as exc:
            logger.warning(
                "OpenCV preview generation failed for %s: %s",
                _redact_source_for_log(file_path),
                exc,
            )

        if thumb_bytes:
            if len(preview_frames) >= 2:
                preview_webp = _encode_animated_webp(
                    preview_frames, PREVIEW_STRIP_MAX_WIDTH, PREVIEW_STRIP_FRAME_MS
                )
                return thumb_bytes, preview_webp
            if decoded_preview_count >= 2:
                return thumb_bytes, None
            return _generate_preview_strip_ffmpeg(file_path, existing_thumb=thumb_bytes)

        return _generate_preview_strip_ffmpeg(file_path)
