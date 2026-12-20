"""Lossless non-DRM Media Source Extensions (MSE) segment capture session and FFmpeg muxer."""

import logging
from pathlib import Path
import re
import shutil
from typing import Any, Dict, List, Tuple

from core_app.core.errors import ErrorCode

logger = logging.getLogger(__name__)

_CODECS_PARAM_RE = re.compile(r'codecs\s*=\s*"([^"]+)"', re.IGNORECASE)
_CODECS_UNQUOTED_RE = re.compile(r"codecs\s*=\s*([^;\s]+)", re.IGNORECASE)
_SAFE_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def parse_mse_mime(mime: str) -> Tuple[str, str, str]:
    """Parse an MSE MIME type string into (track_kind, container_ext, primary_codec)."""
    raw = str(mime or "").strip()
    lower = raw.lower()
    if lower.startswith("audio/"):
        kind = "audio"
    elif lower.startswith("video/"):
        kind = "video"
    else:
        kind = "av"

    if "webm" in lower:
        ext = ".webm"
    elif kind == "audio":
        ext = ".m4a"
    else:
        ext = ".mp4"

    m = _CODECS_PARAM_RE.search(raw) or _CODECS_UNQUOTED_RE.search(raw)
    codec_list = m.group(1) if m else ""
    primary_codec = codec_list.split(",")[0].strip() if codec_list else ""
    if not primary_codec:
        if ext == ".webm":
            primary_codec = "opus" if kind == "audio" else "vp9"
        else:
            primary_codec = "mp4a" if kind == "audio" else "avc1"
    return kind, ext, primary_codec


class MseCaptureSession:
    """Streams non-DRM fMP4/WebM MSE chunks to disk with fail-closed DRM abortion."""

    MAX_TOTAL_BYTES = 4 * 1024 * 1024 * 1024

    def __init__(self, session_id: str, temp_root: Path, page_url: str = "", title: str = ""):
        self.session_id = str(session_id)
        self.session_dir = Path(temp_root) / f"mse_{self.session_id}"
        self.page_url = str(page_url or "").strip()
        self.title = str(title or "").strip()
        self.tracks: Dict[str, Dict[str, Any]] = {}
        self.active: bool = True
        self.drm_aborted: bool = False
        self.drm_reason: str = ""
        self.total_bytes: int = 0

    def append_chunk(self, track_id: str, mime: str, raw_bytes: bytes) -> bool:
        """Append one captured MSE byte buffer chunk to its per-track staging file."""
        if not self.active or self.drm_aborted or not raw_bytes:
            return False
        size = len(raw_bytes)
        if self.total_bytes + size > self.MAX_TOTAL_BYTES:
            return False

        safe_tid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(track_id or "t0"))[:32] or "t0"
        track = self.tracks.get(safe_tid)
        if track is None:
            kind, ext, codec = parse_mse_mime(mime)
            self.session_dir.mkdir(parents=True, exist_ok=True)
            track_path = self.session_dir / f"{safe_tid}{ext}"
            track = {
                "track_id": safe_tid,
                "mime": str(mime or ""),
                "kind": kind,
                "ext": ext,
                "codec": codec,
                "path": track_path,
                "bytes": 0,
                "chunks": 0,
            }
            self.tracks[safe_tid] = track

        with open(track["path"], "ab") as fh:
            fh.write(raw_bytes)
        track["bytes"] += size
        track["chunks"] += 1
        self.total_bytes += size
        return True

    def abort_for_drm(self, reason: str = "DRM detected") -> None:
        """Immediately halt capture and wipe staged bytes when EME DRM is detected."""
        self.drm_aborted = True
        self.active = False
        self.drm_reason = str(reason or "DRM detected")
        self.cleanup()

    def get_stats(self) -> Dict[str, Any]:
        """Summarize captured video, audio, and total byte counts."""
        video_bytes = 0
        audio_bytes = 0
        for tr in self.tracks.values():
            kind = tr.get("kind")
            b = int(tr.get("bytes") or 0)
            if kind == "audio":
                audio_bytes += b
            else:
                video_bytes += b
        return {
            "video_bytes": video_bytes,
            "audio_bytes": audio_bytes,
            "total_bytes": int(self.total_bytes),
            "track_count": len(self.tracks),
            "active": bool(self.active),
            "drm_aborted": bool(self.drm_aborted),
            "drm_reason": self.drm_reason,
        }

    def select_tracks_for_mux(self) -> Tuple[List[Path], str, str]:
        """Select primary video and/or audio staging track paths and detected codecs for muxing."""
        valid = [
            tr
            for tr in self.tracks.values()
            if isinstance(tr.get("path"), Path) and tr["path"].is_file() and int(tr.get("bytes") or 0) > 0
        ]
        if not valid:
            return [], "none", "none"

        video_tracks = [tr for tr in valid if tr["kind"] == "video"]
        audio_tracks = [tr for tr in valid if tr["kind"] == "audio"]
        av_tracks = [tr for tr in valid if tr["kind"] == "av"]

        chosen_v = max(video_tracks, key=lambda t: t["bytes"]) if video_tracks else None
        chosen_a = max(audio_tracks, key=lambda t: t["bytes"]) if audio_tracks else None

        if chosen_v is None and chosen_a is None and av_tracks:
            chosen_v = max(av_tracks, key=lambda t: t["bytes"])
            return [chosen_v["path"]], str(chosen_v.get("codec") or "avc1"), "mp4a"

        inputs: List[Path] = []
        vcodec = "none"
        acodec = "none"
        if chosen_v is not None:
            inputs.append(chosen_v["path"])
            vcodec = str(chosen_v.get("codec") or "avc1")
        if chosen_a is not None:
            inputs.append(chosen_a["path"])
            acodec = str(chosen_a.get("codec") or "mp4a")
        return inputs, vcodec, acodec

    def cleanup(self) -> None:
        """Remove all staged MSE capture files."""
        shutil.rmtree(self.session_dir, ignore_errors=True)


async def mux_mse_session(
    session: MseCaptureSession,
    ytdlp_pipeline,
    output_stem: str = "",
) -> Dict[str, Any]:
    """Losslessly repackage captured MSE video/audio segments into .mp4, .mkv, .m4a, or .webm."""
    if session.drm_aborted:
        return {
            "success": False,
            "error_code": ErrorCode.INGEST_DRM_UNSUPPORTED,
            "detail": session.drm_reason,
        }

    ffmpeg_path = ytdlp_pipeline.get_ffmpeg_exe()
    if not ffmpeg_path:
        return {"success": False, "error_code": ErrorCode.COMPONENT_MISSING}

    input_paths, vcodec, acodec = session.select_tracks_for_mux()
    if not input_paths:
        return {
            "success": False,
            "error_code": ErrorCode.INGEST_PARSE_FAILED,
            "detail": "No captured MSE segments",
        }

    if vcodec == "none" and acodec != "none":
        ac_low = acodec.lower()
        container = "m4a" if ("mp4a" in ac_low or "aac" in ac_low or input_paths[0].suffix == ".m4a") else "webm"
    else:
        container = ytdlp_pipeline.select_container(vcodec, acodec, embed_multi_lang_subs=False)

    cleaned_stem = _SAFE_NAME_RE.sub("_", str(output_stem or session.title or "")).strip().strip(".")[:120]
    safe_stem = cleaned_stem or f"capture_{session.session_id}"
    out_dir = session.session_dir / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    output_path = out_dir / f"{safe_stem}.{container}"

    if len(input_paths) == 1 and vcodec == "none":
        cmd = [str(ffmpeg_path), "-y", "-hide_banner", "-loglevel", "error", "-i", str(input_paths[0]), "-c:a", "copy", str(output_path)]
    elif len(input_paths) == 1 and acodec == "none":
        cmd = [str(ffmpeg_path), "-y", "-hide_banner", "-loglevel", "error", "-i", str(input_paths[0]), "-c:v", "copy"]
        if container == "mp4":
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(str(output_path))
    else:
        cmd = ytdlp_pipeline.build_ffmpeg_mux_command(
            ffmpeg_path,
            [str(p) for p in input_paths],
            str(output_path),
            container=container,
        )

    rc, _stdout_txt, err_txt = await ytdlp_pipeline._run_subprocess_streaming(cmd, cwd=session.session_dir)
    if rc != 0 or not output_path.is_file() or output_path.stat().st_size <= 0:
        logger.warning("FFmpeg MSE mux failed (rc=%s): %s", rc, err_txt.strip())
        return {
            "success": False,
            "error_code": ErrorCode.TASK_FAILED,
            "detail": err_txt.strip(),
        }

    return {
        "success": True,
        "output_path": str(output_path),
        "container": container,
        "total_bytes": int(output_path.stat().st_size),
    }
