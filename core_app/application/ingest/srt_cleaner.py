"""YouTube rolling SRT subtitle deduplication and runtime yt-dlp postprocessor plugin generator."""

from datetime import timedelta
import logging
from pathlib import Path
import re
from typing import Iterable, List, Optional, Tuple

from core_app.core import utils

logger = logging.getLogger(__name__)

_TIMECODE_RE = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")


class SubtitleCue:
    """Represents a single SRT subtitle entry with timedelta bounds and trimmed text."""

    def __init__(self, start: timedelta, end: timedelta, text: str):
        self.start = start
        self.end = end
        self.text = str(text or "").strip()

    @staticmethod
    def format_duration(duration: timedelta) -> str:
        total_ms = max(0, int(round(duration.total_seconds() * 1000)))
        whole_sec, ms = divmod(total_ms, 1000)
        hours, rem = divmod(whole_sec, 3600)
        minutes, seconds = divmod(rem, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"

    def __str__(self) -> str:
        return f"{self.format_duration(self.start)} --> {self.format_duration(self.end)}\n{self.text}\n\n"


def _parse_timecode_line(line: str) -> Optional[Tuple[timedelta, timedelta]]:
    if "-->" not in line:
        return None
    m = _TIMECODE_RE.match(line.strip())
    if not m:
        return None
    g = [int(x) for x in m.groups()]
    start = timedelta(hours=g[0], minutes=g[1], seconds=g[2], milliseconds=g[3])
    end = timedelta(hours=g[4], minutes=g[5], seconds=g[6], milliseconds=g[7])
    return start, end


def parse_srt(subtitle_text: str) -> List[SubtitleCue]:
    """Parse raw SRT content into a list of SubtitleCue entries."""
    normalized = str(subtitle_text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = [x for x in normalized.split("\n") if x.strip()]
    lines.extend(["", ""])
    cues: List[SubtitleCue] = []
    idx = 0
    n = len(lines)
    while idx < n:
        tc = _parse_timecode_line(lines[idx])
        if tc:
            offset = 0
            buf: List[str] = []
            while idx + offset + 2 < n and not _parse_timecode_line(lines[idx + offset + 2]):
                buf.append(lines[idx + offset + 1])
                offset += 1
            start, end = tc
            cues.append(SubtitleCue(start, end, "\n".join(buf)))
            idx += offset + 1
        else:
            idx += 1
    return cues


def dedupe_youtube_srt(cues: Iterable[SubtitleCue]) -> List[SubtitleCue]:
    """Deduplicate rolling auto-generated YouTube captions and fix overlapping timestamps."""
    output: List[SubtitleCue] = []
    previous: Optional[SubtitleCue] = None

    for cue in cues:
        cue.text = cue.text.strip()
        if not cue.text:
            continue
        if cue.start >= cue.end:
            cue.start, cue.end = cue.end, cue.start

        if previous is None:
            previous = cue
            continue

        duration = cue.end - cue.start
        if duration < timedelta(milliseconds=150) and cue.text in previous.text:
            previous.end = max(previous.end, cue.end)
            continue

        cur_lines = cue.text.split("\n")
        prev_lines = previous.text.split("\n")
        merged_single = False

        if cur_lines[0].strip() == prev_lines[-1].strip():
            if len(prev_lines) == 1 and len(prev_lines[0].split(" ")) < 2 and len(prev_lines[0]) > 2:
                merged_single = True
                remainder = "\n".join(cur_lines[1:]).strip()
                cue.text = f"{cur_lines[0]} {remainder}".strip() if remainder else cur_lines[0]
            else:
                cue.text = "\n".join(cur_lines[1:]).strip()
                if not cue.text:
                    previous.end = max(previous.end, cue.end)
                    continue
        elif len(cue.text.split()) <= 2:
            previous.end = max(previous.end, cue.end)
            previous.text = f"{previous.text} {cue.text}".strip()
            continue

        if cue.start <= previous.end:
            clamped = cue.start - timedelta(milliseconds=1)
            previous.end = clamped if clamped > previous.start else previous.start + timedelta(milliseconds=1)

        if not merged_single:
            output.append(previous)
        previous = cue

    if previous is not None:
        output.append(previous)
    return output


def format_srt(cues: Iterable[SubtitleCue]) -> str:
    """Serialize deduplicated SubtitleCue items into valid SRT text."""
    blocks = []
    for idx, cue in enumerate(cues, start=1):
        if cue.text.strip():
            blocks.append(f"{idx}\n{cue}")
    return "".join(blocks).strip()


def clean_srt_text(subtitle_text: str) -> str:
    """Parse, deduplicate, and re-serialize YouTube SRT text."""
    cues = parse_srt(subtitle_text)
    if not cues:
        return str(subtitle_text or "").strip()
    deduped = dedupe_youtube_srt(cues)
    return format_srt(deduped)


def clean_srt_file(file_path: Path) -> bool:
    """Clean an on-disk SRT file in-place using UTF-8, returning True when updated."""
    path = Path(file_path)
    if not path.is_file():
        return False
    raw = path.read_text(encoding="utf-8", errors="replace")
    cleaned = clean_srt_text(raw)
    if cleaned and cleaned != raw.strip():
        path.write_text(cleaned + "\n", encoding="utf-8")
        return True
    return False


_YTDLP_PLUGIN_SOURCE = '''"""Self-contained yt-dlp PostProcessor plugin normalizing YouTube rolling captions."""

from datetime import timedelta
import os
import re

from yt_dlp.postprocessor import FFmpegSubtitlesConvertorPP
from yt_dlp.postprocessor.common import PostProcessor

_TC_RE = re.compile(r"(\\d+):(\\d+):(\\d+)[,.](\\d+)\\s*-->\\s*(\\d+):(\\d+):(\\d+)[,.](\\d+)")


class _Cue:
    def __init__(self, start, end, text):
        self.start = start
        self.end = end
        self.text = str(text or "").strip()

    @staticmethod
    def _fmt(dur):
        total_ms = max(0, int(round(dur.total_seconds() * 1000)))
        whole_sec, ms = divmod(total_ms, 1000)
        hrs, rem = divmod(whole_sec, 3600)
        mins, secs = divmod(rem, 60)
        return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"

    def __str__(self):
        return f"{self._fmt(self.start)} --> {self._fmt(self.end)}\\n{self.text}\\n\\n"


def _parse_tc(line):
    if "-->" not in line:
        return None
    m = _TC_RE.match(line.strip())
    if not m:
        return None
    g = [int(x) for x in m.groups()]
    return (
        timedelta(hours=g[0], minutes=g[1], seconds=g[2], milliseconds=g[3]),
        timedelta(hours=g[4], minutes=g[5], seconds=g[6], milliseconds=g[7]),
    )


def _clean_srt(raw):
    norm = str(raw or "").lstrip("\\ufeff").replace("\\r\\n", "\\n").replace("\\r", "\\n")
    lines = [x for x in norm.split("\\n") if x.strip()] + ["", ""]
    cues = []
    i = 0
    while i < len(lines):
        tc = _parse_tc(lines[i])
        if tc:
            y = 0
            buf = []
            while i + y + 2 < len(lines) and not _parse_tc(lines[i + y + 2]):
                buf.append(lines[i + y + 1])
                y += 1
            cues.append(_Cue(tc[0], tc[1], "\\n".join(buf)))
            i += y + 1
        else:
            i += 1
    out = []
    prev = None
    for cue in cues:
        cue.text = cue.text.strip()
        if not cue.text:
            continue
        if cue.start >= cue.end:
            cue.start, cue.end = cue.end, cue.start
        if prev is None:
            prev = cue
            continue
        if (cue.end - cue.start) < timedelta(milliseconds=150) and cue.text in prev.text:
            prev.end = max(prev.end, cue.end)
            continue
        cur_lines = cue.text.split("\\n")
        prev_lines = prev.text.split("\\n")
        merged = False
        if cur_lines[0].strip() == prev_lines[-1].strip():
            if len(prev_lines) == 1 and len(prev_lines[0].split(" ")) < 2 and len(prev_lines[0]) > 2:
                merged = True
                rem = "\\n".join(cur_lines[1:]).strip()
                cue.text = f"{cur_lines[0]} {rem}".strip() if rem else cur_lines[0]
            else:
                cue.text = "\\n".join(cur_lines[1:]).strip()
                if not cue.text:
                    prev.end = max(prev.end, cue.end)
                    continue
        elif len(cue.text.split()) <= 2:
            prev.end = max(prev.end, cue.end)
            prev.text = f"{prev.text} {cue.text}".strip()
            continue
        if cue.start <= prev.end:
            clamped = cue.start - timedelta(milliseconds=1)
            prev.end = clamped if clamped > prev.start else prev.start + timedelta(milliseconds=1)
        if not merged:
            out.append(prev)
        prev = cue
    if prev is not None:
        out.append(prev)
    return "".join(f"{idx}\\n{c}" for idx, c in enumerate(out, 1)).strip()


class srt_fixPP(PostProcessor):
    SUPPORTED_EXTS = ("srt",)

    def run(self, info):
        files_to_delete, info = FFmpegSubtitlesConvertorPP(self._downloader, "srt").run(info)
        subtitles = info.get("requested_subtitles") or {}
        if not subtitles:
            return [], info
        for lang, sub_info in list(subtitles.items()):
            if sub_info.get("ext") not in self.SUPPORTED_EXTS:
                continue
            data = sub_info.get("data")
            fp = sub_info.get("filepath")
            if not data and fp and os.path.isfile(fp):
                with open(fp, "r", encoding="utf-8", errors="replace") as fh:
                    data = fh.read()
            if not data:
                continue
            cleaned = _clean_srt(data)
            if cleaned:
                sub_info["data"] = cleaned
                if fp:
                    with open(fp, "w", encoding="utf-8") as fh:
                        fh.write(cleaned + "\\n")
        return files_to_delete, info
'''


def ensure_srt_fix_plugin_dir(base_dir: Optional[Path] = None) -> Path:
    """Ensure the yt-dlp srt_fix plugin exists on disk and return the `--plugin-dir` path."""
    root = (
        Path(base_dir)
        if base_dir is not None
        else (utils.get_writable_vendor_dir() / "yt-dlp" / "plugins" / "srt_fix")
    )
    pp_dir = root / "yt_dlp_plugins" / "postprocessor"
    pp_file = pp_dir / "srt_fix.py"
    try:
        pp_dir.mkdir(parents=True, exist_ok=True)
        existing = pp_file.read_text(encoding="utf-8") if pp_file.is_file() else ""
        if existing != _YTDLP_PLUGIN_SOURCE:
            pp_file.write_text(_YTDLP_PLUGIN_SOURCE, encoding="utf-8")
    except OSError as exc:
        logger.debug("Failed writing srt_fix yt-dlp plugin at %s: %s", pp_file, exc)
    return root
