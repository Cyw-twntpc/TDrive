"""Strategies 1 & 3 pipeline: yt-dlp metadata parsing, disk precheck, and lossless FFmpeg muxing."""

import asyncio
import json
import logging
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlparse

import aiohttp

from core_app.application.ingest.ephemeral_cookies import EphemeralCookieFile, sweep_stale_cookie_files
from core_app.application.ingest.proxy_utils import create_aiohttp_session, http_proxy_kwargs
from core_app.application.ingest.process_utils import (
    YTDLP_PROGRESS_TEMPLATE,
    assign_process_to_kill_job,
    close_job_handle,
    extract_after_move_filepath,
    parse_ytdlp_progress_line,
    terminate_process_tree_sync,
)
from core_app.application.ingest.srt_cleaner import clean_srt_file, ensure_srt_fix_plugin_dir
from core_app.application.ingest.ytdlp_manager import YtDlpManager
from core_app.core import utils
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager

logger = logging.getLogger(__name__)


@dataclass
class YtDlpDownloadOptions:
    """Structured download and post-processing options for YtDlpIngestPipeline.download_and_mux."""

    task_id: str
    url: str
    format_id: str = "bestvideo+bestaudio/best"
    vcodec: str = "avc1"
    acodec: str = "mp4a"
    estimated_bytes: int = 0
    subtitle_mode: str = "none"
    subtitle_langs: List[str] = field(default_factory=list)
    proxy: str = ""
    cookies: List[Dict[str, Any]] = field(default_factory=list)
    headers: Optional[Dict[str, str]] = None
    stage_callback: Optional[Callable[[str, str], None]] = None
    output_stem: Optional[str] = None
    track_mode: str = "av"
    progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None
    playlist_position: Optional[int] = None
    requires_playlist_items: bool = False
    time_frame: Optional[Tuple[float, float]] = None
    split_chapters: bool = False
    include_auto_subs: Optional[bool] = None
    embed_metadata: Optional[bool] = None
    embed_chapters: Optional[bool] = None
    embed_thumbnail: Optional[bool] = None
    crop_audio_thumbnail: Optional[bool] = None
    remove_source_data: Optional[bool] = None
    sponsorblock: Optional[bool] = None
    speed_limit_kbps: Optional[int] = None


@dataclass
class _ResolvedDownloadPlan:
    """Normalized track, container, codec, and SettingsManager-resolved flags for a yt-dlp run."""

    mode: str
    vc_lower: str
    is_audio_only: bool
    effective_sub_mode: str
    subs: List[str]
    container: str
    resolved_format_id: str
    is_youtube: bool
    eff_auto_subs: bool
    eff_embed_meta: bool
    eff_embed_chap: bool
    eff_embed_thumb: bool
    eff_crop_thumb: bool
    eff_remove_src: bool
    eff_sponsorblock: bool
    eff_speed_limit: int
    safe_stem: str


_MP4_VCODECS = ("avc1", "h264", "h.264", "hevc", "hvc1", "hev1", "h265")
_MP4_ACODECS = ("mp4a", "aac", "mp3")
_PARTIAL_PATTERNS = ("*.part*", "*.ytdl", "*.vtt", "*.srt", "*.ass", "*.lrc")
_SKIP_EXTS = (".part", ".ytdl", ".srt", ".vtt", ".ass", ".lrc", ".jpg", ".jpeg", ".png", ".webp", ".description")


class YtDlpIngestPipeline:
    """Executes Strategy 1/3 yt-dlp extraction and lossless FFmpeg container packaging."""

    METADATA_PARSE_TIMEOUT_SEC = 35.0

    def __init__(
        self,
        ytdlp_manager: Optional[YtDlpManager] = None,
        vendor_manager=None,
        settings_manager: Optional[SettingsManager] = None,
    ):
        self.ytdlp_manager = ytdlp_manager if ytdlp_manager is not None else YtDlpManager()
        self.vendor_manager = vendor_manager
        self.settings_manager = settings_manager if settings_manager is not None else SettingsManager()
        self._active_procs: Set[asyncio.subprocess.Process] = set()
        self._active_proc_jobs: Dict[asyncio.subprocess.Process, Optional[int]] = {}

    def resolve_temp_root(self) -> Path:
        """Resolve configured ingestTempDir or fall back to user_data/ingest_temp."""
        configured = str(self.settings_manager.get("ingestTempDir", "") or "").strip()
        if configured:
            return Path(configured)
        return utils.get_user_data_dir() / "ingest_temp"

    def check_free_space(self, estimated_bytes: int, temp_dir: Optional[Path] = None) -> Tuple[bool, int, int]:
        """Verify free_bytes >= 2.2 * estimated_bytes before staging downloads/muxing."""
        target = Path(temp_dir) if temp_dir is not None else self.resolve_temp_root()
        target.mkdir(parents=True, exist_ok=True)
        required = int(max(0, estimated_bytes) * 2.2)
        usage = shutil.disk_usage(target)
        return usage.free >= required, int(usage.free), required

    @staticmethod
    def select_container(vcodec: str, acodec: str, embed_multi_lang_subs: bool = False) -> str:
        """Select lossless .mp4 (+faststart) vs .mkv container based on codecs and subtitle embedding."""
        vc = str(vcodec or "").lower()
        ac = str(acodec or "").lower()
        if embed_multi_lang_subs:
            return "mkv"
        v_ok = (not vc or vc == "none") or any(tok in vc for tok in _MP4_VCODECS)
        a_ok = (not ac or ac == "none") or any(tok in ac for tok in _MP4_ACODECS)
        return "mp4" if (v_ok and a_ok) else "mkv"

    def get_ffmpeg_exe(self) -> Optional[str]:
        """Locate managed ffmpeg.exe exclusively via VendorComponentManager (never falls back to system PATH)."""
        if self.vendor_manager is not None:
            comp_dir = self.vendor_manager.get_component_path("ffmpeg")
            if comp_dir:
                for candidate in (Path(comp_dir) / "ffmpeg.exe", Path(comp_dir) / "bin" / "ffmpeg.exe"):
                    if candidate.is_file():
                        return str(candidate)
        return None

    @staticmethod
    def build_ffmpeg_mux_command(
        ffmpeg_path: str,
        input_paths: List[str],
        output_path: str,
        container: str = "mp4",
        subtitle_paths: Optional[List[str]] = None,
    ) -> List[str]:
        """Build a lossless FFmpeg stream-copy muxing command (zero transcoding)."""
        cmd = [str(ffmpeg_path), "-y", "-hide_banner", "-loglevel", "error"]
        for inp in input_paths:
            cmd.extend(["-i", str(inp)])
        for sub in subtitle_paths or []:
            cmd.extend(["-i", str(sub)])
        cmd.extend(["-c:v", "copy", "-c:a", "copy"])
        if subtitle_paths and container.lower() == "mkv":
            cmd.extend(["-c:s", "srt"])
        if container.lower() == "mp4":
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(str(output_path))
        return cmd

    def _build_ytdlp_base_cmd(
        self,
        ytdlp_path: str,
        proxy: str = "",
        cookie_cfg_path: Optional[Path] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> List[str]:
        cmd = [str(ytdlp_path), "--ignore-config", "--no-warnings"]
        deno_path = self.ytdlp_manager.get_deno_path()
        if deno_path:
            cmd.extend(["--js-runtimes", f"deno:{deno_path}"])
        if proxy:
            cmd.extend(["--proxy", str(proxy)])
        if cookie_cfg_path is not None:
            cmd.extend(["--config-location", str(cookie_cfg_path)])
        for k, v in (headers or {}).items():
            if k.lower() != "cookie":
                cmd.extend(["--add-header", f"{k}:{v}"])
        return cmd

    @staticmethod
    def has_partial_download_files(task_dir: Path) -> bool:
        """Return True if resume fragments or sidecar partial files already exist inside task_dir."""
        if not task_dir.is_dir():
            return False
        for pattern in _PARTIAL_PATTERNS:
            try:
                if next(task_dir.glob(pattern), None) is not None:
                    return True
            except OSError:
                continue
        return False

    @staticmethod
    def _kill_process_sync(proc: asyncio.subprocess.Process, job_handle: Optional[int] = None) -> bool:
        return terminate_process_tree_sync(proc, job_handle=job_handle)

    def terminate_active_processes(self) -> int:
        """Terminate any live yt-dlp/ffmpeg/deno process trees so Windows handles and locks release cleanly."""
        killed = 0
        for proc in list(self._active_procs):
            job_handle = self._active_proc_jobs.pop(proc, None)
            if self._kill_process_sync(proc, job_handle=job_handle):
                killed += 1
            transport = getattr(proc, "_transport", None)
            if transport is not None and not transport.is_closing():
                try:
                    transport.close()
                except Exception:
                    pass
        return killed

    async def _run_subprocess(self, cmd: List[str], cwd: Optional[Path] = None) -> Tuple[int, str, str]:
        return await self._run_subprocess_streaming(cmd, cwd=cwd, line_callback=None)

    async def _run_subprocess_streaming(
        self,
        cmd: List[str],
        cwd: Optional[Path] = None,
        line_callback: Optional[Callable[[str], None]] = None,
    ) -> Tuple[int, str, str]:
        # Honor per-instance _run_subprocess monkeypatches used by unit tests.
        if "_run_subprocess" in self.__dict__:
            rc, out_txt, err_txt = await self._run_subprocess(cmd, cwd=cwd)
            if line_callback is not None:
                for line in (out_txt + "\n" + err_txt).splitlines():
                    if line.strip():
                        line_callback(line)
            return rc, out_txt, err_txt

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd else None,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
        )
        job_handle = assign_process_to_kill_job(getattr(proc, "pid", 0))
        self._active_procs.add(proc)
        self._active_proc_jobs[proc] = job_handle
        out_lines: List[str] = []
        err_lines: List[str] = []

        async def _pump(stream, sink: List[str]) -> None:
            if stream is None:
                return
            # Read in bounded chunks rather than StreamReader.readline() so single-line
            # yt-dlp JSON payloads larger than asyncio's 64 KiB line limit never raise ValueError.
            if line_callback is None:
                raw_parts: List[bytes] = []
                while True:
                    chunk = await stream.read(65536)
                    if not chunk:
                        break
                    raw_parts.append(chunk)
                if raw_parts:
                    sink.append(b"".join(raw_parts).decode("utf-8", errors="replace"))
                return

            buf = bytearray()
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    nl_idx = buf.find(b"\n")
                    if nl_idx < 0:
                        break
                    line_bytes = bytes(buf[:nl_idx])
                    del buf[: nl_idx + 1]
                    text_line = line_bytes.decode("utf-8", errors="replace").rstrip("\r")
                    sink.append(text_line)
                    if text_line:
                        try:
                            line_callback(text_line)
                        except Exception as exc:
                            logger.debug("Subprocess line callback error: %s", exc)
            if buf:
                text_line = bytes(buf).decode("utf-8", errors="replace").rstrip("\r")
                sink.append(text_line)
                if text_line:
                    try:
                        line_callback(text_line)
                    except Exception as exc:
                        logger.debug("Subprocess line callback error: %s", exc)

        try:
            await asyncio.gather(_pump(proc.stdout, out_lines), _pump(proc.stderr, err_lines))
            rc = await proc.wait()
            return int(rc or 0), "\n".join(out_lines), "\n".join(err_lines)
        except BaseException:
            self._kill_process_sync(proc, job_handle=job_handle)
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except (Exception, asyncio.CancelledError):
                pass
            transport = getattr(proc, "_transport", None)
            if transport is not None and not transport.is_closing():
                try:
                    transport.close()
                except Exception:
                    pass
            raise
        finally:
            self._active_procs.discard(proc)
            close_job_handle(self._active_proc_jobs.pop(proc, job_handle), terminate=False)

    @staticmethod
    def _should_prefer_single_video(url: str) -> bool:
        """Prefer --no-playlist on single-video URLs so Mix/Radio or collection params do not hang or hide formats."""
        parsed = urlparse(str(url or "").strip())
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        if host == "youtu.be" or host.endswith(".youtu.be"):
            return bool(path.strip("/"))
        if host == "youtube.com" or host.endswith(".youtube.com"):
            if path.startswith("/playlist"):
                return False
            qs = parse_qs(parsed.query or "")
            if path.startswith("/watch") and bool(qs.get("v")):
                return True
            if path.startswith(("/shorts/", "/live/", "/embed/", "/clip/")):
                return True
            return False
        if host == "b23.tv" or host.endswith(".b23.tv"):
            return bool(path.strip("/"))
        if host.endswith(("bilibili.com", "bilibili.tv")):
            if "/list/" in path or "/medialist/" in path:
                return False
            return path.startswith("/video/") or "/bangumi/play/ep" in path
        if host.endswith("vimeo.com"):
            return path.startswith("/video/") or bool(re.match(r"^/\d+", path))
        if host.endswith("dailymotion.com"):
            return path.startswith("/video/")
        if host == "dai.ly" or host.endswith(".dai.ly"):
            return bool(path.strip("/"))
        if host.endswith("tiktok.com"):
            return "/video/" in path or "/photo/" in path
        if host in ("twitter.com", "www.twitter.com", "x.com", "www.x.com") or host.endswith((".twitter.com", ".x.com")):
            return "/status/" in path
        if host.endswith("nicovideo.jp"):
            return path.startswith("/watch/")
        if host == "nico.ms" or host.endswith(".nico.ms"):
            return bool(path.strip("/"))
        return False

    async def parse_metadata(
        self,
        url: str,
        proxy: str = "",
        cookies: Optional[List[Dict[str, Any]]] = None,
        headers: Optional[Dict[str, str]] = None,
        include_super_resolution: bool = False,
    ) -> Dict[str, Any]:
        """Parse single-video or playlist JSON metadata via yt-dlp --dump-single-json."""
        ytdlp_path = self.ytdlp_manager.get_ytdlp_path()
        if not ytdlp_path:
            return {"success": False, "error_code": ErrorCode.COMPONENT_MISSING}

        playlist_flag = "--no-playlist" if self._should_prefer_single_video(url) else "--flat-playlist"
        with EphemeralCookieFile(cookies or []) as cookie_ctx:
            cmd = self._build_ytdlp_base_cmd(
                ytdlp_path,
                proxy=proxy,
                cookie_cfg_path=cookie_ctx.config_path,
                headers=headers,
            )
            cmd.extend(["--dump-single-json", playlist_flag, str(url)])
            try:
                rc, stdout_txt, stderr_txt = await asyncio.wait_for(
                    self._run_subprocess(cmd),
                    timeout=self.METADATA_PARSE_TIMEOUT_SEC,
                )
            except asyncio.TimeoutError:
                logger.warning(
                    "yt-dlp metadata parse timed out after %.1fs for %s",
                    self.METADATA_PARSE_TIMEOUT_SEC,
                    utils.sanitize_url_for_log(url),
                )
                return {"success": False, "error_code": ErrorCode.INGEST_PARSE_FAILED, "detail": "timeout"}

        if rc != 0 or not stdout_txt.strip():
            logger.warning("yt-dlp metadata parse failed (rc=%s): %s", rc, stderr_txt.strip())
            return {"success": False, "error_code": ErrorCode.INGEST_PARSE_FAILED, "detail": stderr_txt.strip()}

        try:
            raw = json.loads(stdout_txt)
        except (ValueError, TypeError) as exc:
            logger.warning("yt-dlp metadata JSON decode failed for %s: %s", utils.sanitize_url_for_log(url), exc)
            return {"success": False, "error_code": ErrorCode.INGEST_PARSE_FAILED, "detail": str(exc)}
        entries_raw = raw.get("entries")
        is_playlist = isinstance(entries_raw, list) and len(entries_raw) > 0
        domain = (urlparse(str(raw.get("webpage_url") or url)).hostname or "").lower()

        formats = []
        for fmt in raw.get("formats") or []:
            if not isinstance(fmt, dict):
                continue
            fmt_id = str(fmt.get("format_id") or "").strip()
            ext = str(fmt.get("ext") or "").strip()
            protocol = str(fmt.get("protocol") or "").strip().lower()
            vcodec = str(fmt.get("vcodec") or "none").strip()
            acodec = str(fmt.get("acodec") or "none").strip()
            fmt_note = str(fmt.get("format_note") or "").strip()
            if not fmt_id or ext.lower() == "mhtml" or protocol == "mhtml":
                continue
            if vcodec.lower() == "none" and acodec.lower() == "none":
                continue
            if not include_super_resolution and fmt_id.lower().endswith("-sr"):
                continue
            language = str(fmt.get("language") or "").strip()
            has_audio_desc = ("audiodesc" in fmt_id.lower()) or ("audio description" in fmt_note.lower())
            formats.append({
                "format_id": fmt_id,
                "ext": ext,
                "width": int(fmt.get("width") or 0),
                "height": int(fmt.get("height") or 0),
                "fps": float(fmt.get("fps") or 0.0),
                "vcodec": vcodec,
                "acodec": acodec,
                "abr": float(fmt.get("abr") or 0.0),
                "tbr": float(fmt.get("tbr") or 0.0),
                "filesize": int(fmt.get("filesize") or fmt.get("filesize_approx") or 0),
                "format_note": fmt_note,
                "language": language,
                "has_audio_desc": has_audio_desc,
            })

        manual_subs = sorted(k for k in (raw.get("subtitles") or {}).keys() if k != "live_chat")
        manual_set = set(manual_subs)
        auto_subs = sorted(
            k for k in (raw.get("automatic_captions") or {}).keys() if k != "live_chat" and k not in manual_set
        )
        subtitle_entries = (
            [{"lang": code, "is_auto": False} for code in manual_subs]
            + [{"lang": code, "is_auto": True} for code in auto_subs]
        )

        parsed_entries: List[Dict[str, Any]] = []
        url_counts: Dict[str, int] = {}
        for idx, e in enumerate(entries_raw or []):
            if not isinstance(e, dict):
                continue
            e_url = str(e.get("url") or e.get("webpage_url") or "")
            if e_url:
                url_counts[e_url] = url_counts.get(e_url, 0) + 1
            parsed_entries.append({
                "id": str(e.get("id") or idx),
                "title": str(e.get("title") or f"Item {idx + 1}"),
                "url": e_url,
                "duration": float(e.get("duration") or 0.0),
                "playlist_position": int(e.get("playlist_index") or (idx + 1)),
            })
        for entry_item in parsed_entries:
            e_url = entry_item.get("url") or ""
            entry_item["requires_playlist_items"] = bool(e_url and url_counts.get(e_url, 0) > 1)

        return {
            "success": True,
            "title": str(raw.get("title") or "Untitled"),
            "domain": domain,
            "duration": float(raw.get("duration") or 0.0),
            "estimated_size": int(raw.get("filesize") or raw.get("filesize_approx") or 0),
            "thumbnail_url": raw.get("thumbnail"),
            "is_playlist": is_playlist,
            "entries": parsed_entries,
            "formats": formats,
            "subtitles": manual_subs,
            "auto_subtitles": auto_subs,
            "subtitle_entries": subtitle_entries,
        }

    async def download_thumbnail_bytes(
        self,
        thumb_url: Optional[str],
        proxy: str = "",
        session: Optional[aiohttp.ClientSession] = None,
    ) -> Optional[bytes]:
        """Fetch external source thumbnail bytes for reuse in UploadStrategy."""
        if not thumb_url:
            return None
        owns_session = session is None
        if session is not None:
            active = session
            eff_proxy = "" if not http_proxy_kwargs(proxy) else str(proxy)
        else:
            active, eff_proxy = create_aiohttp_session(proxy, timeout=aiohttp.ClientTimeout(total=15))
        try:
            kwargs = http_proxy_kwargs(eff_proxy)
            async with active.get(str(thumb_url), **kwargs) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    return data if len(data) <= 5 * 1024 * 1024 else None
                return None
        except Exception as exc:
            logger.debug(
                "Thumbnail prefetch skipped for %s: %s",
                utils.sanitize_url_for_log(str(thumb_url)),
                exc,
            )
            return None
        finally:
            if owns_session:
                await active.close()

    async def _strip_source_metadata_inplace(
        self,
        ffmpeg_path: str,
        media_path: Path,
        cwd: Path,
    ) -> None:
        """Losslessly strip source description/url metadata from downloaded media using FFmpeg."""
        tmp_path = media_path.with_name(f"{media_path.stem}.clean{media_path.suffix}")
        cmd = [
            str(ffmpeg_path),
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(media_path),
            "-map",
            "0",
            "-c",
            "copy",
            "-metadata",
            "comment=",
            "-metadata",
            "description=",
            "-metadata",
            "purl=",
            "-metadata",
            "synopsis=",
            "-metadata",
            "url=",
            str(tmp_path),
        ]
        rc, _out, err = await self._run_subprocess_streaming(cmd, cwd=cwd)
        if rc == 0 and tmp_path.is_file() and tmp_path.stat().st_size > 0:
            import os
            os.replace(tmp_path, media_path)
        elif tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
            logger.debug("FFmpeg metadata strip skipped for %s: %s", media_path.name, err.strip())

    def _setting_bool(self, key: str, default: bool) -> bool:
        val = self.settings_manager.get(key, default)
        if isinstance(val, str):
            return val.strip().lower() not in ("false", "0", "no", "")
        return bool(val)

    def _resolve_download_options(self, options: YtDlpDownloadOptions) -> _ResolvedDownloadPlan:
        """Resolve track mode, container, YouTube codec rules, and tri-state settings overrides."""
        mode = str(options.track_mode or "av").strip().lower()
        if mode not in ("av", "audio", "video"):
            mode = "av"

        vc_lower = str(options.vcodec or "").strip().lower()
        ac_lower = str(options.acodec or "").strip().lower()
        is_audio_only = (mode == "audio") or (vc_lower == "none" and ac_lower not in ("", "none"))

        effective_sub_mode = options.subtitle_mode if (mode == "av" and not is_audio_only) else "none"
        subs = list(options.subtitle_langs or []) if effective_sub_mode in ("embed", "external_srt") else []
        embed_multi = effective_sub_mode == "embed" and len(subs) > 1

        if is_audio_only:
            container = ""
            default_format_id = "bestaudio[ext=m4a]/bestaudio/best"
        elif mode == "video":
            container = self.select_container(options.vcodec, "none", embed_multi_lang_subs=False)
            default_format_id = "bestvideo/best"
        else:
            container = self.select_container(options.vcodec, options.acodec, embed_multi_lang_subs=embed_multi)
            default_format_id = "bestvideo+bestaudio/best"

        resolved_format_id = str(options.format_id or "").strip() or default_format_id
        host = (urlparse(str(options.url)).hostname or "").lower()
        is_youtube = "youtube" in host or "youtu.be" in host
        if (
            sys.platform == "win32"
            and is_youtube
            and mode == "av"
            and container == "mp4"
            and resolved_format_id == "bestvideo+bestaudio/best"
        ):
            resolved_format_id = "bestvideo+(bestaudio[acodec!=opus]/bestaudio)/best"

        def _bool_opt(override: Optional[bool], key: str, default: bool) -> bool:
            return self._setting_bool(key, default) if override is None else bool(override)

        if options.speed_limit_kbps is None:
            try:
                eff_speed_limit = int(self.settings_manager.get("ingestSpeedLimitKbps", 0) or 0)
            except (TypeError, ValueError):
                eff_speed_limit = 0
        else:
            eff_speed_limit = int(options.speed_limit_kbps or 0)

        safe_stem = ""
        if options.output_stem:
            safe_stem = (
                "".join(ch if ch not in '<>:"/\\|?*' else "_" for ch in str(options.output_stem))
                .strip()
                .strip(".")[:120]
            )

        return _ResolvedDownloadPlan(
            mode=mode,
            vc_lower=vc_lower,
            is_audio_only=is_audio_only,
            effective_sub_mode=effective_sub_mode,
            subs=subs,
            container=container,
            resolved_format_id=resolved_format_id,
            is_youtube=is_youtube,
            eff_auto_subs=_bool_opt(options.include_auto_subs, "ingestIncludeAutoSubs", True),
            eff_embed_meta=_bool_opt(options.embed_metadata, "ingestEmbedMetadata", True),
            eff_embed_chap=_bool_opt(options.embed_chapters, "ingestEmbedChapters", True),
            eff_embed_thumb=_bool_opt(options.embed_thumbnail, "ingestEmbedThumbnail", True),
            eff_crop_thumb=_bool_opt(options.crop_audio_thumbnail, "ingestCropAudioThumbnail", True),
            eff_remove_src=_bool_opt(options.remove_source_data, "ingestRemoveSourceData", False),
            eff_sponsorblock=_bool_opt(options.sponsorblock, "ingestSponsorBlock", False),
            eff_speed_limit=eff_speed_limit,
            safe_stem=safe_stem,
        )

    def _build_ytdlp_cmd(
        self,
        ytdlp_path: str,
        ffmpeg_path: str,
        options: YtDlpDownloadOptions,
        plan: _ResolvedDownloadPlan,
        output_tpl: str,
        *,
        has_partial: bool,
        cookie_cfg_path: Optional[Path],
    ) -> List[str]:
        """Construct the full yt-dlp CLI invocation for a resolved download plan."""
        cmd = self._build_ytdlp_base_cmd(
            ytdlp_path,
            proxy=options.proxy,
            cookie_cfg_path=cookie_cfg_path,
            headers=options.headers,
        )
        cmd.extend([
            "--progress", "--newline", "--progress-delta", "0.75",
            "--progress-template", YTDLP_PROGRESS_TEMPLATE,
            "--print", "after_move:filepath",
            "-t", "sleep",
            "--concurrent-fragments", "4",
            "--no-mtime",
            "--no-force-overwrites" if has_partial else "--force-overwrites",
            "--ffmpeg-location", str(Path(ffmpeg_path).parent),
            "-f", plan.resolved_format_id,
        ])
        if options.requires_playlist_items and options.playlist_position and int(options.playlist_position) > 0:
            cmd.extend(["--playlist-items", str(int(options.playlist_position))])
        elif self._should_prefer_single_video(options.url):
            cmd.append("--no-playlist")
        if not plan.is_audio_only and plan.container:
            cmd.extend(["--merge-output-format", plan.container])
        cmd.extend(["-o", output_tpl])
        if options.split_chapters:
            chap_stem = plan.safe_stem or "%(title).120B"
            cmd.extend([
                "--split-chapters",
                "-o", f"chapter:{chap_stem} - %(section_number)03d.%(ext)s",
                "--postprocessor-args", "SplitChapters:-map_metadata 0 -map_chapters -1",
            ])
        if options.time_frame and len(options.time_frame) == 2:
            try:
                t_start, t_end = float(options.time_frame[0]), float(options.time_frame[1])
                if t_end > t_start >= 0.0:
                    cmd.extend(["--download-sections", f"*{t_start:.3f}-{t_end:.3f}"])
            except (TypeError, ValueError):
                pass
        if plan.subs and plan.effective_sub_mode in ("embed", "external_srt"):
            cmd.extend([
                "--write-subs", "--sub-langs", ",".join(plan.subs) + ",-live_chat",
                "--sub-format", "srt/best", "--convert-subs", "srt",
            ])
            if plan.is_youtube:
                cmd.extend(["--sleep-subtitles", "30"])
            if plan.eff_auto_subs:
                cmd.append("--write-auto-subs")
            cmd.extend(["--plugin-dir", str(ensure_srt_fix_plugin_dir()), "--use-postprocessor", "srt_fix"])
            if plan.effective_sub_mode == "embed":
                cmd.extend(["--embed-subs", "--compat-options", "no-keep-subs"])
        if plan.eff_embed_meta:
            cmd.append("--embed-metadata")
        if plan.eff_embed_chap:
            cmd.append("--embed-chapters")
        if plan.eff_embed_thumb:
            cmd.extend(["--embed-thumbnail", "--convert-thumbnails", "jpg"])
            if plan.is_audio_only and plan.eff_crop_thumb:
                cmd.extend([
                    "--postprocessor-args",
                    "ThumbnailsConvertor+ffmpeg_o:-vf crop='min(iw,ih)':'min(iw,ih)'",
                ])
        if plan.eff_sponsorblock:
            cmd.extend(["--sponsorblock-remove", "default"])
        if plan.eff_speed_limit > 0:
            cmd.extend(["--limit-rate", f"{plan.eff_speed_limit}K"])
        cmd.append(str(options.url))
        return cmd

    async def _remux_output_if_needed(
        self,
        ffmpeg_path: str,
        task_id: str,
        task_dir: Path,
        primary_file: Path,
        plan: _ResolvedDownloadPlan,
        stage_callback: Optional[Callable[[str, str], None]],
        log_tail: str,
    ) -> Tuple[Optional[Path], str, Optional[Dict[str, Any]]]:
        """Losslessly remux non-MP4 downloads into MP4 when required by the resolved plan."""
        if plan.is_audio_only:
            return primary_file, (primary_file.suffix.lstrip(".").lower() or "m4a"), None
        keep_native_auto = (
            plan.mode == "av"
            and plan.resolved_format_id.startswith("bestvideo")
            and plan.vc_lower in ("", "auto")
            and primary_file.suffix.lower() in (".mkv", ".webm")
        )
        if keep_native_auto:
            return primary_file, primary_file.suffix.lstrip(".").lower(), None
        if stage_callback and plan.container == "mp4":
            stage_callback("muxing", "Packaging... may take several minutes")
        if plan.container == "mp4" and primary_file.suffix.lower() != ".mp4":
            muxed_out = primary_file.with_suffix(".mp4")
            mux_cmd = self.build_ffmpeg_mux_command(
                ffmpeg_path, [str(primary_file)], str(muxed_out), container="mp4"
            )
            mrc, _mout, merr = await self._run_subprocess_streaming(mux_cmd, cwd=task_dir)
            if mrc != 0 or not muxed_out.is_file():
                logger.warning("FFmpeg lossless mux failed for %s: %s", task_id, merr)
                return None, plan.container, {
                    "success": False,
                    "error_code": ErrorCode.TASK_FAILED,
                    "detail": merr,
                    "log_tail": (log_tail + "\n" + merr).strip(),
                }
            return muxed_out, plan.container, None
        return primary_file, plan.container, None

    async def _postprocess_outputs(
        self,
        ffmpeg_path: str,
        task_dir: Path,
        final_paths: List[Path],
        options: YtDlpDownloadOptions,
        plan: _ResolvedDownloadPlan,
    ) -> Tuple[List[Path], List[Path]]:
        """Apply final output rename, optional metadata stripping, and external SRT cleanup."""
        if plan.safe_stem and not options.split_chapters:
            single_path = final_paths[0]
            desired_path = single_path.with_name(f"{plan.safe_stem}{single_path.suffix}")
            if single_path != desired_path and single_path.exists():
                if desired_path.exists():
                    desired_path.unlink()
                single_path.rename(desired_path)
                final_paths = [desired_path]
        if plan.eff_remove_src:
            for mpath in final_paths:
                await self._strip_source_metadata_inplace(ffmpeg_path, mpath, cwd=task_dir)
        srt_files = [p for p in task_dir.iterdir() if p.is_file() and p.suffix.lower() == ".srt"]
        if plan.effective_sub_mode == "external_srt":
            for srt_path in srt_files:
                clean_srt_file(srt_path)
        return final_paths, srt_files

    async def download_and_mux(
        self,
        task_id: str = "",
        url: str = "",
        format_id: str = "bestvideo+bestaudio/best",
        vcodec: str = "avc1",
        acodec: str = "mp4a",
        estimated_bytes: int = 0,
        subtitle_mode: str = "none",
        subtitle_langs: Optional[List[str]] = None,
        proxy: str = "",
        cookies: Optional[List[Dict[str, Any]]] = None,
        headers: Optional[Dict[str, str]] = None,
        stage_callback: Optional[Callable[[str, str], None]] = None,
        output_stem: Optional[str] = None,
        track_mode: str = "av",
        progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        playlist_position: Optional[int] = None,
        requires_playlist_items: bool = False,
        time_frame: Optional[Tuple[float, float]] = None,
        split_chapters: bool = False,
        include_auto_subs: Optional[bool] = None,
        embed_metadata: Optional[bool] = None,
        embed_chapters: Optional[bool] = None,
        embed_thumbnail: Optional[bool] = None,
        crop_audio_thumbnail: Optional[bool] = None,
        remove_source_data: Optional[bool] = None,
        sponsorblock: Optional[bool] = None,
        speed_limit_kbps: Optional[int] = None,
        *,
        options: Optional[YtDlpDownloadOptions] = None,
    ) -> Dict[str, Any]:
        """Download media to <ingestTempDir>/<task_id>/ with live progress and lossless FFmpeg muxing."""
        opts = options or YtDlpDownloadOptions(
            task_id=task_id, url=url, format_id=format_id, vcodec=vcodec, acodec=acodec,
            estimated_bytes=estimated_bytes, subtitle_mode=subtitle_mode,
            subtitle_langs=list(subtitle_langs or []), proxy=proxy, cookies=list(cookies or []),
            headers=headers, stage_callback=stage_callback, output_stem=output_stem,
            track_mode=track_mode, progress_callback=progress_callback,
            playlist_position=playlist_position, requires_playlist_items=requires_playlist_items,
            time_frame=time_frame, split_chapters=split_chapters,
            include_auto_subs=include_auto_subs, embed_metadata=embed_metadata,
            embed_chapters=embed_chapters, embed_thumbnail=embed_thumbnail,
            crop_audio_thumbnail=crop_audio_thumbnail, remove_source_data=remove_source_data,
            sponsorblock=sponsorblock, speed_limit_kbps=speed_limit_kbps,
        )
        ytdlp_path = self.ytdlp_manager.get_ytdlp_path()
        ffmpeg_path = self.get_ffmpeg_exe()
        if not ytdlp_path or not ffmpeg_path:
            return {"success": False, "error_code": ErrorCode.COMPONENT_MISSING}

        task_dir = self.resolve_temp_root() / str(opts.task_id)
        ok_space, free_b, req_b = self.check_free_space(opts.estimated_bytes, self.resolve_temp_root())
        if not ok_space:
            return {
                "success": False,
                "error_code": ErrorCode.INGEST_DISK_SPACE_LOW,
                "free_bytes": free_b,
                "required_bytes": req_b,
            }

        task_dir.mkdir(parents=True, exist_ok=True)
        plan = self._resolve_download_options(opts)
        if opts.stage_callback:
            opts.stage_callback("fetching", "Downloading media tracks...")

        output_tpl = (
            str(task_dir / f"{plan.safe_stem}.%(ext)s")
            if plan.safe_stem
            else str(task_dir / "%(title).120B.%(ext)s")
        )
        has_partial = self.has_partial_download_files(task_dir)
        log_lines: List[str] = []

        def _on_line(raw_line: str) -> None:
            log_lines.append(raw_line)
            if len(log_lines) > 120:
                del log_lines[: len(log_lines) - 120]
            if opts.progress_callback is not None:
                evt = parse_ytdlp_progress_line(raw_line)
                if evt is not None:
                    opts.progress_callback(evt)

        with EphemeralCookieFile(opts.cookies or []) as cookie_ctx:
            cmd = self._build_ytdlp_cmd(
                ytdlp_path, ffmpeg_path, opts, plan, output_tpl,
                has_partial=has_partial, cookie_cfg_path=cookie_ctx.config_path,
            )
            rc, stdout_txt, stderr_txt = await self._run_subprocess_streaming(
                cmd, cwd=task_dir, line_callback=_on_line,
            )

        log_tail = "\n".join(log_lines[-80:] if log_lines else (stderr_txt or "").splitlines()[-80:])
        if rc != 0:
            # Preserve .part files on failure so retry can resume without re-downloading.
            logger.warning("yt-dlp download failed for %s (rc=%s): %s", opts.task_id, rc, stderr_txt.strip())
            return {
                "success": False,
                "error_code": ErrorCode.TASK_FAILED,
                "detail": stderr_txt.strip(),
                "log_tail": log_tail,
            }

        all_media_files = sorted(
            [p for p in task_dir.iterdir() if p.is_file() and not p.name.endswith(_SKIP_EXTS)],
            key=lambda p: p.name,
        )
        if not all_media_files:
            return {"success": False, "error_code": ErrorCode.TASK_FAILED, "log_tail": log_tail}

        if opts.split_chapters:
            final_paths = list(all_media_files)
            result_container = final_paths[0].suffix.lstrip(".").lower() or (plan.container or "mp4")
        else:
            printed_path = extract_after_move_filepath((stdout_txt or "").splitlines(), root_dir=task_dir)
            primary_file = (
                printed_path
                if (printed_path is not None and printed_path.is_file())
                else max(all_media_files, key=lambda p: p.stat().st_size)
            )
            remuxed, result_container, err_payload = await self._remux_output_if_needed(
                ffmpeg_path, opts.task_id, task_dir, primary_file, plan, opts.stage_callback, log_tail
            )
            if err_payload is not None or remuxed is None:
                return err_payload or {"success": False, "error_code": ErrorCode.TASK_FAILED, "log_tail": log_tail}
            final_paths = [remuxed]

        final_paths, srt_files = await self._postprocess_outputs(ffmpeg_path, task_dir, final_paths, opts, plan)
        return {
            "success": True,
            "task_dir": str(task_dir),
            "output_path": str(final_paths[0]),
            "output_paths": [str(p) for p in final_paths],
            "container": result_container,
            "external_srt_paths": [str(p) for p in srt_files] if plan.effective_sub_mode == "external_srt" else [],
            "log_tail": log_tail,
        }

    def cleanup_task_dir(self, task_id: str) -> None:
        """Immediately remove temporary workspace directory on completion or cancellation."""
        task_dir = self.resolve_temp_root() / str(task_id)
        shutil.rmtree(task_dir, ignore_errors=True)

    def sweep_orphan_temp_dirs(self, preserve_task_ids: Optional[Set[str]] = None) -> int:
        """Sweep leftover ingest_temp task directories while preserving recoverable incomplete tasks."""
        sweep_stale_cookie_files()
        root = self.resolve_temp_root()
        if not root.is_dir():
            return 0
        preserved = {str(t) for t in (preserve_task_ids or set())}
        removed = 0
        for entry in list(root.iterdir()):
            if entry.is_dir() and entry.name != ".cookies" and entry.name not in preserved:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        return removed
