"""MP4/MOV/M4A faststart detection and optional upload-time remuxing."""

import logging
import os
import shutil
import subprocess
import tempfile
from typing import Optional

logger = logging.getLogger(__name__)

FASTSTART_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mov", ".m4v", ".m4a"})


def _read_box_header_from_file(f, file_size: int) -> Optional[tuple[str, int]]:
    """Read one top-level ISO BMFF box header, returning (type, end_offset) or None."""
    start = f.tell()
    if start + 8 > file_size:
        return None
    header = f.read(8)
    if len(header) < 8:
        return None
    size = int.from_bytes(header[:4], "big")
    box_type = header[4:8].decode("ascii", errors="ignore")
    header_size = 8
    if size == 1:
        if start + 16 > file_size:
            return None
        large = f.read(8)
        if len(large) < 8:
            return None
        size = int.from_bytes(large, "big")
        header_size = 16
    elif size == 0:
        size = file_size - start
    if size < header_size:
        return None
    end = start + size
    if end > file_size:
        return None
    return box_type, end


def _inspect_mp4_moov_layout_file(file_path: str) -> str:
    """Walk top-level boxes with seeks to classify faststart layout without reading mdat payloads."""
    try:
        file_size = os.path.getsize(file_path)
        with open(file_path, "rb") as f:
            pos = 0
            while pos + 8 <= file_size:
                f.seek(pos)
                parsed = _read_box_header_from_file(f, file_size)
                if parsed is None:
                    return "unknown"
                box_type, end = parsed
                if box_type == "moov":
                    return "faststart"
                if box_type == "mdat":
                    return "moov_after_mdat"
                if end <= pos:
                    return "unknown"
                pos = end
        return "unknown"
    except OSError as exc:
        logger.debug("MP4 layout inspection failed for %s: %s", file_path, exc)
        return "unknown"


def _inspect_mp4_moov_layout_buffer(source: bytes | bytearray | memoryview) -> str:
    """Inspect a prefix buffer for top-level moov/mdat ordering."""
    mv = memoryview(source)
    total_len = len(mv)
    pos = 0
    while pos + 8 <= total_len:
        size = int.from_bytes(mv[pos:pos + 4], "big")
        raw_type = bytes(mv[pos + 4:pos + 8])
        if any(b < 0x20 or b > 0x7E for b in raw_type):
            return "unknown"
        box_type = raw_type.decode("ascii", errors="ignore")
        header_size = 8
        if size == 1:
            if pos + 16 > total_len:
                return "unknown"
            size = int.from_bytes(mv[pos + 8:pos + 16], "big")
            header_size = 16
        elif size == 0:
            size = total_len - pos
        if size < header_size:
            return "unknown"
        if box_type == "moov":
            return "faststart"
        if box_type == "mdat":
            return "moov_after_mdat"
        end = pos + size
        if end <= pos or end > total_len:
            return "unknown"
        pos = end
    return "unknown"


def inspect_mp4_moov_layout(source: bytes | bytearray | memoryview | str) -> str:
    """Return 'faststart', 'moov_after_mdat', or 'unknown' for a path or in-memory prefix."""
    if isinstance(source, str):
        return _inspect_mp4_moov_layout_file(source)
    if isinstance(source, (bytes, bytearray, memoryview)):
        return _inspect_mp4_moov_layout_buffer(source)
    return "unknown"


def _remove_silently(path: str) -> None:
    try:
        if path and os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


def prepare_faststart_upload_file(
    file_path: str,
    temp_dir: Optional[str] = None,
    min_free_margin_bytes: int = 256 * 1024 * 1024,
) -> Optional[str]:
    """Remux a non-faststart MP4-family file to a temporary faststart copy, or return None."""
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in FASTSTART_EXTENSIONS:
        return None
    if inspect_mp4_moov_layout(file_path) != "moov_after_mdat":
        return None

    try:
        from core_app.application.file_system.thumbnail.video_generator import _resolve_managed_ffmpeg_exe

        ffmpeg_exe = _resolve_managed_ffmpeg_exe()
    except Exception as exc:
        logger.debug("Managed FFmpeg lookup failed for faststart remux: %s", exc)
        ffmpeg_exe = None
    if not ffmpeg_exe:
        return None

    try:
        file_size = os.path.getsize(file_path)
    except OSError as exc:
        logger.debug("Faststart remux size check failed for %s: %s", file_path, exc)
        return None

    target_dir = temp_dir or tempfile.gettempdir()
    try:
        os.makedirs(target_dir, exist_ok=True)
        free_bytes = shutil.disk_usage(target_dir).free
    except OSError as exc:
        logger.debug("Faststart remux temp dir unavailable (%s): %s", target_dir, exc)
        return None
    if free_bytes < file_size + int(min_free_margin_bytes):
        logger.debug(
            "Faststart remux skipped for %s: insufficient disk space (free=%d, need=%d)",
            file_path,
            free_bytes,
            file_size + int(min_free_margin_bytes),
        )
        return None

    try:
        fd, out_path = tempfile.mkstemp(prefix="tdrive_faststart_", suffix=f".faststart{ext}", dir=target_dir)
        os.close(fd)
    except OSError as exc:
        logger.debug("Faststart temp file creation failed: %s", exc)
        return None

    timeout_sec = max(60.0, min(600.0, file_size / (5 * 1024 * 1024)))
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    base_cmd = [
        ffmpeg_exe,
        "-y",
        "-v",
        "error",
        "-i",
        file_path,
    ]
    tail_cmd = ["-c", "copy", "-movflags", "+faststart", out_path]
    try:
        result = subprocess.run(
            base_cmd + ["-map", "0"] + tail_cmd,
            capture_output=True,
            timeout=timeout_sec,
            creationflags=creationflags,
        )
        if getattr(result, "returncode", 1) != 0:
            # Retry once without -map 0 when unsupported data/tmcd streams block mapping.
            result = subprocess.run(
                base_cmd + tail_cmd,
                capture_output=True,
                timeout=timeout_sec,
                creationflags=creationflags,
            )
        if getattr(result, "returncode", 1) != 0:
            _remove_silently(out_path)
            return None
        if not os.path.exists(out_path) or os.path.getsize(out_path) <= 0:
            _remove_silently(out_path)
            return None
        if inspect_mp4_moov_layout(out_path) != "faststart":
            _remove_silently(out_path)
            return None
        return out_path
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("Faststart remux failed for %s: %s", file_path, exc)
        _remove_silently(out_path)
        return None
