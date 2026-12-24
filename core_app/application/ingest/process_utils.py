"""Subprocess Job-Object tree termination, real-time yt-dlp progress/path parsers, and timeframe parsing."""

import ctypes
import ctypes.wintypes
import logging
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

YTDLP_PROGRESS_PREFIX = "[TDrive] Progress;"
YTDLP_PROGRESS_TEMPLATE = (
    "[TDrive] Progress;%(progress.status)s;%(progress.downloaded_bytes)s;"
    "%(progress.total_bytes)s;%(progress.total_bytes_estimate)s;%(progress.speed)s;%(progress.eta)s"
)

_SLEEP_RE = re.compile(r"\[download\]\s+Sleeping\s+([0-9]+(?:\.[0-9]+)?)\s+second", re.IGNORECASE)
_LOG_PREFIXES = (
    "[tdrive]",
    "[download]",
    "[info]",
    "[merger]",
    "[extractaudio]",
    "[thumbnailsconvertor]",
    "[metadata]",
    "[splitchapters]",
    "[sponsorblock]",
    "[fixup",
    "warning:",
    "error:",
)

_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


if sys.platform == "win32":
    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", ctypes.wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", ctypes.wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", ctypes.wintypes.DWORD),
            ("SchedulingClass", ctypes.wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]
else:
    # Non-Windows fallback keeps the symbol defined for static analyzers.
    _JOBOBJECT_EXTENDED_LIMIT_INFORMATION: Any = None


def assign_process_to_kill_job(pid: int) -> Optional[int]:
    """Bind a child PID to a Windows kill-on-close Job Object so child ffmpeg/deno trees exit cleanly."""
    if sys.platform != "win32" or not pid or int(pid) <= 0:
        return None
    kernel32 = getattr(getattr(ctypes, "windll", None), "kernel32", None)
    if kernel32 is None:
        return None

    job_handle: Optional[int] = None
    proc_handle: Optional[int] = None
    try:
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = ctypes.wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            ctypes.wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = ctypes.wintypes.BOOL
        kernel32.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
        kernel32.OpenProcess.restype = ctypes.wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = ctypes.wintypes.BOOL
        kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
        kernel32.CloseHandle.restype = ctypes.wintypes.BOOL

        job_handle = kernel32.CreateJobObjectW(None, None)
        if not job_handle:
            return None

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            job_handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            kernel32.CloseHandle(job_handle)
            return None

        proc_handle = kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, int(pid))
        if not proc_handle:
            kernel32.CloseHandle(job_handle)
            return None

        assigned = kernel32.AssignProcessToJobObject(job_handle, proc_handle)
        kernel32.CloseHandle(proc_handle)
        proc_handle = None
        if not assigned:
            kernel32.CloseHandle(job_handle)
            return None
        return int(job_handle)
    except Exception as exc:
        logger.debug("Win32 Job Object assignment skipped for pid=%s: %s", pid, exc)
        if proc_handle:
            try:
                kernel32.CloseHandle(proc_handle)
            except Exception:
                pass
        if job_handle:
            try:
                kernel32.CloseHandle(job_handle)
            except Exception:
                pass
        return None


def close_job_handle(job_handle: Optional[int], terminate: bool = False) -> None:
    """Optionally terminate and release a Windows Job Object handle."""
    if sys.platform != "win32" or not job_handle:
        return
    kernel32 = getattr(getattr(ctypes, "windll", None), "kernel32", None)
    if kernel32 is None:
        return
    try:
        if terminate:
            kernel32.TerminateJobObject.argtypes = [ctypes.wintypes.HANDLE, ctypes.wintypes.UINT]
            kernel32.TerminateJobObject.restype = ctypes.wintypes.BOOL
            kernel32.TerminateJobObject(ctypes.wintypes.HANDLE(int(job_handle)), 1)
    except Exception as exc:
        logger.debug("TerminateJobObject skipped: %s", exc)
    try:
        kernel32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
        kernel32.CloseHandle.restype = ctypes.wintypes.BOOL
        kernel32.CloseHandle(ctypes.wintypes.HANDLE(int(job_handle)))
    except Exception as exc:
        logger.debug("CloseHandle skipped for job object: %s", exc)


def terminate_process_tree_sync(proc: Any, job_handle: Optional[int] = None) -> bool:
    """Terminate a child process and all spawned descendants (yt-dlp, ffmpeg, deno)."""
    killed = False
    if job_handle is not None:
        close_job_handle(job_handle, terminate=True)
        killed = True

    pid = getattr(proc, "pid", None)
    returncode = getattr(proc, "returncode", None)
    if returncode is None and sys.platform == "win32" and pid:
        try:
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(int(pid))],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=creationflags,
                timeout=3,
                check=False,
            )
            killed = True
        except Exception as exc:
            logger.debug("taskkill tree fallback skipped for pid=%s: %s", pid, exc)

    try:
        if getattr(proc, "returncode", None) is None and callable(getattr(proc, "kill", None)):
            proc.kill()
            killed = True
    except (ProcessLookupError, OSError):
        pass
    return killed


def _parse_optional_float(raw: str) -> Optional[float]:
    txt = str(raw or "").strip()
    if not txt or txt.upper() in ("NA", "N/A", "NONE", "UNKNOWN"):
        return None
    try:
        return float(txt)
    except ValueError:
        return None


def parse_ytdlp_progress_line(line: str) -> Optional[Dict[str, Any]]:
    """Parse structured yt-dlp progress template lines or sleep notices into typed dicts."""
    clean = str(line or "").strip()
    if not clean:
        return None

    if clean.startswith(YTDLP_PROGRESS_PREFIX):
        fields = clean.split(";")
        if len(fields) != 7:
            return None
        status = str(fields[1] or "").strip().lower() or "downloading"
        dl = int(_parse_optional_float(fields[2]) or 0)
        total = int(_parse_optional_float(fields[3]) or 0)
        est = int(_parse_optional_float(fields[4]) or 0)
        eff_total = total if total > 0 else est
        speed = float(_parse_optional_float(fields[5]) or 0.0)
        eta = float(_parse_optional_float(fields[6]) or -1.0)
        if status == "finished":
            percent = 100.0
        elif eff_total > 0:
            percent = max(0.0, min(100.0, (dl / eff_total) * 100.0))
        else:
            percent = 0.0
        return {
            "kind": "progress",
            "status": status,
            "downloaded_bytes": max(0, dl),
            "total_bytes": max(0, eff_total),
            "percent": round(percent, 2),
            "speed": max(0.0, speed),
            "eta": eta,
        }

    m = _SLEEP_RE.search(clean)
    if m:
        return {
            "kind": "sleeping",
            "sleep_seconds": float(m.group(1)),
        }
    return None


def extract_after_move_filepath(
    stdout_lines: List[str],
    root_dir: Optional[Path] = None,
) -> Optional[Path]:
    """Locate the final moved media file printed by yt-dlp `--print after_move:filepath`."""
    for raw in reversed(stdout_lines or []):
        line = str(raw or "").strip().strip('"').strip("'")
        if not line:
            continue
        lower = line.lower()
        if any(lower.startswith(prefix) for prefix in _LOG_PREFIXES):
            continue
        if lower.endswith((".part", ".ytdl")):
            continue
        candidate = Path(line)
        if not candidate.is_absolute() and root_dir is not None:
            candidate = Path(root_dir) / candidate
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def parse_time_to_seconds(raw: str) -> Optional[float]:
    """Parse SS, MM:SS, or HH:MM:SS(.ms) strings into non-negative float seconds."""
    text = str(raw or "").strip().replace(",", ".")
    if not text:
        return None
    parts = text.split(":")
    if len(parts) > 3:
        return None
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    if any(n < 0 for n in nums):
        return None
    if len(nums) == 1:
        return nums[0]
    if len(nums) == 2:
        mins, secs = nums
        if secs >= 60:
            return None
        return mins * 60.0 + secs
    hours, mins, secs = nums
    if mins >= 60 or secs >= 60:
        return None
    return hours * 3600.0 + mins * 60.0 + secs


def format_seconds_hms(seconds: float) -> str:
    """Format non-negative seconds as HH:MM:SS (with .mmm suffix when sub-second)."""
    val = max(0.0, float(seconds or 0.0))
    total_ms = int(round(val * 1000))
    whole_sec, ms = divmod(total_ms, 1000)
    hours, rem = divmod(whole_sec, 3600)
    mins, secs = divmod(rem, 60)
    if ms:
        return f"{hours:02d}:{mins:02d}:{secs:02d}.{ms:03d}"
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


def parse_time_frame(
    start_raw: str,
    end_raw: str,
    total_duration: float = 0.0,
) -> Optional[Tuple[float, float]]:
    """Validate and resolve a (start_sec, end_sec) clip window, returning None if blank or invalid."""
    s_txt = str(start_raw or "").strip()
    e_txt = str(end_raw or "").strip()
    if not s_txt and not e_txt:
        return None

    start_sec = 0.0 if not s_txt else parse_time_to_seconds(s_txt)
    if start_sec is None:
        return None

    if e_txt:
        end_sec = parse_time_to_seconds(e_txt)
    elif total_duration and float(total_duration) > start_sec:
        end_sec = float(total_duration)
    else:
        return None

    if end_sec is None or end_sec <= start_sec:
        return None
    return (float(start_sec), float(end_sec))
