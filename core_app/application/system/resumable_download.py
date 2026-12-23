"""Shared HTTP Range resumable file downloader and SHA-256 integrity verifier."""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import aiohttp

logger = logging.getLogger(__name__)

_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_GITHUB_SHA256_DIGEST_RE = re.compile(r"^sha256:([0-9a-fA-F]{64})$")
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_CONTENT_RANGE_416_RE = re.compile(r"^bytes\s+\*/(\d+)$", re.IGNORECASE)


def parse_github_asset_sha256(asset: Optional[dict]) -> str:
    """Extract lowercase SHA-256 hex digest from GitHub Releases asset['digest'] if present."""
    if not isinstance(asset, dict):
        return ""
    raw_digest = str(asset.get("digest") or "").strip()
    match = _GITHUB_SHA256_DIGEST_RE.match(raw_digest)
    return match.group(1).lower() if match else ""


async def fetch_github_release_asset_digests(
    session: aiohttp.ClientSession,
    api_url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout_seconds: float = 10.0,
) -> Dict[str, str]:
    """Fetch {asset_name: sha256_hex} digests from a GitHub Releases API release object."""
    try:
        req_timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with session.get(api_url, headers=headers, timeout=req_timeout, allow_redirects=True) as resp:
            if api_url.lower().startswith("https://"):
                final_url = str(getattr(resp, "url", "") or "")
                if final_url.lower().startswith("http://"):
                    logger.warning("Rejected insecure HTTPS->HTTP redirect for %s -> %s", api_url, final_url)
                    return {}
            if resp.status != 200:
                logger.debug("GitHub release digest fetch from %s returned HTTP %s", api_url, resp.status)
                return {}
            data = await resp.json()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Failed fetching GitHub release digests from %s: %s", api_url, exc)
        return {}

    if not isinstance(data, dict):
        return {}
    digests: Dict[str, str] = {}
    for asset in data.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = os.path.basename(str(asset.get("name") or "").strip())
        digest = parse_github_asset_sha256(asset)
        if name and digest:
            digests[name] = digest
    return digests


def parse_sha256_manifest(text: str) -> Dict[str, str]:
    """Parse standard sha256sum output lines into a lowercase {filename: hex_digest} mapping."""
    result: Dict[str, str] = {}
    if not text:
        return result
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.match(line)
        if match:
            digest = match.group(1).lower()
            filename = os.path.basename(match.group(2).strip())
            result[filename] = digest
            continue
        # Support single-hash .sha256 files containing only the 64-char hex string
        if len(line) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in line):
            result["*"] = line.lower()
    return result


def compute_file_sha256(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute the lowercase SHA-256 hex digest of a local file synchronously."""
    digest = hashlib.sha256()
    with open(file_path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest().lower()


def _read_meta(meta_path: Path) -> Dict[str, Any]:
    """Load persisted partial download metadata if available and valid JSON."""
    if not meta_path.is_file():
        return {}
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        logger.debug("Ignoring unreadable download metadata %s: %s", meta_path, exc)
        return {}


def _write_meta(meta_path: Path, meta: Dict[str, Any]) -> None:
    """Atomically persist partial download metadata alongside the .part file."""
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = meta_path.with_suffix(".meta.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, meta_path)
    except OSError as exc:
        logger.debug("Failed to write download metadata %s: %s", meta_path, exc)
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def clear_partial_download(part_path: Path, meta_path: Path) -> None:
    """Remove partial download file and its sidecar metadata."""
    for target in (part_path, meta_path):
        if target.exists():
            try:
                target.unlink()
            except OSError as exc:
                logger.warning("Failed to remove partial file %s: %s", target, exc)


async def fetch_text_with_timeout(
    session: aiohttp.ClientSession,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    timeout_seconds: float = 10.0,
    max_bytes: int = 256 * 1024,
    proxy: str = "",
) -> Optional[str]:
    """Fetch a bounded UTF-8 text resource (such as a checksum manifest), rejecting oversized or downgraded redirects."""
    try:
        req_timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        req_kwargs: Dict[str, Any] = {"headers": headers, "timeout": req_timeout, "allow_redirects": True}
        if proxy:
            req_kwargs["proxy"] = proxy
        async with session.get(url, **req_kwargs) as resp:
            if url.lower().startswith("https://"):
                final_url = str(getattr(resp, "url", "") or "")
                if final_url.lower().startswith("http://"):
                    logger.warning("Rejected insecure HTTPS->HTTP downgrade redirect for %s -> %s", url, final_url)
                    return None
            if resp.status != 200:
                logger.debug("Checksum fetch from %s returned HTTP %s", url, resp.status)
                return None
            content_len_raw = getattr(resp, "headers", {}).get("Content-Length") if hasattr(resp, "headers") else None
            if content_len_raw is not None:
                try:
                    if int(content_len_raw) > max_bytes:
                        logger.warning("Text resource %s exceeds max_bytes (%d)", url, max_bytes)
                        return None
                except ValueError:
                    pass
            content_stream = getattr(resp, "content", None)
            if content_stream is not None and callable(getattr(content_stream, "read", None)):
                buf = bytearray()
                while True:
                    remaining = (max_bytes + 1) - len(buf)
                    if remaining <= 0:
                        break
                    piece = await content_stream.read(remaining)
                    if not piece:
                        break
                    buf.extend(piece)
                if len(buf) > max_bytes:
                    logger.warning("Text resource %s exceeded %d byte cap", url, max_bytes)
                    return None
                return bytes(buf).decode("utf-8", errors="replace")
            text = await resp.text(encoding="utf-8", errors="replace")
            if len(text.encode("utf-8", errors="replace")) > max_bytes:
                logger.warning("Text resource %s exceeded %d byte cap", url, max_bytes)
                return None
            return text
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Optional text fetch failed for %s: %s", url, exc)
        return None


def _parse_total_from_headers(resp, offset: int) -> int:
    """Determine full expected byte length from Content-Range or Content-Length headers."""
    content_range = resp.headers.get("Content-Range", "")
    if content_range:
        match = _CONTENT_RANGE_RE.match(content_range.strip())
        if match and match.group(3) != "*":
            return int(match.group(3))
    cl = resp.headers.get("Content-Length")
    if cl is not None and str(cl).isdigit():
        return offset + int(cl) if resp.status == 206 else int(cl)
    return 0


async def download_with_resume(
    session: aiohttp.ClientSession,
    url: str,
    part_path: Path,
    meta_path: Path,
    *,
    headers: Optional[Dict[str, str]] = None,
    on_progress: Optional[Callable[[Dict[str, Any]], Any]] = None,
    max_retries: int = 3,
    chunk_size: int = 262144,
    emit_interval_sec: float = 0.12,
    proxy: str = "",
) -> Dict[str, Any]:
    """Download a file to part_path using HTTP Range resumption and transient-error retries."""
    part_path.parent.mkdir(parents=True, exist_ok=True)
    meta = _read_meta(meta_path)

    # Discard stale partial file when URL changes
    if meta.get("url") and meta.get("url") != url:
        clear_partial_download(part_path, meta_path)
        meta = {}

    meta["url"] = url
    _write_meta(meta_path, meta)

    last_error: Optional[Exception] = None
    backoff_delays = (1.5, 3.0)

    for attempt in range(max_retries):
        existing_bytes = part_path.stat().st_size if part_path.is_file() else 0
        req_headers = dict(headers or {})
        if existing_bytes > 0:
            req_headers["Range"] = f"bytes={existing_bytes}-"
            if meta.get("etag"):
                req_headers["If-Range"] = meta["etag"]
            elif meta.get("last_modified"):
                req_headers["If-Range"] = meta["last_modified"]

        try:
            timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_connect=30, sock_read=60)
            req_kwargs: Dict[str, Any] = {"headers": req_headers, "timeout": timeout, "allow_redirects": True}
            if proxy:
                req_kwargs["proxy"] = proxy
            async with session.get(url, **req_kwargs) as resp:
                if url.lower().startswith("https://"):
                    final_url = str(getattr(resp, "url", "") or "")
                    if final_url.lower().startswith("http://"):
                        raise ValueError(f"Rejected insecure HTTPS->HTTP redirect to {final_url}")
                status = resp.status

                if status == 416:
                    cr_416 = resp.headers.get("Content-Range", "").strip()
                    m_416 = _CONTENT_RANGE_416_RE.match(cr_416)
                    remote_total = int(m_416.group(1)) if m_416 else int(meta.get("total_bytes") or 0)
                    if existing_bytes > 0 and remote_total > 0 and existing_bytes == remote_total:
                        logger.info("Partial download already complete (%d bytes) for %s", existing_bytes, url)
                        return {"success": True, "downloaded_bytes": existing_bytes, "total_bytes": remote_total, "resumed": True}
                    # Out-of-sync partial size; reset and restart from byte 0
                    clear_partial_download(part_path, meta_path)
                    meta = {"url": url}
                    _write_meta(meta_path, meta)
                    continue

                if status not in (200, 206):
                    raise aiohttp.ClientResponseError(
                        resp.request_info,
                        resp.history,
                        status=status,
                        message=f"Unexpected HTTP status {status}",
                        headers=resp.headers,
                    )

                resumed = False
                write_mode = "wb"
                start_offset = 0

                if status == 206 and existing_bytes > 0:
                    cr = resp.headers.get("Content-Range", "").strip()
                    m_cr = _CONTENT_RANGE_RE.match(cr)
                    if m_cr and int(m_cr.group(1)) == existing_bytes:
                        resumed = True
                        write_mode = "ab"
                        start_offset = existing_bytes
                    else:
                        logger.warning("Server returned invalid Content-Range '%s' for offset %d; restarting.", cr, existing_bytes)
                        clear_partial_download(part_path, meta_path)
                        meta = {"url": url}
                        _write_meta(meta_path, meta)
                        continue

                total_bytes = _parse_total_from_headers(resp, start_offset)
                if total_bytes <= 0 and meta.get("total_bytes"):
                    total_bytes = int(meta["total_bytes"])

                meta.update({
                    "url": url,
                    "etag": resp.headers.get("ETag") or meta.get("etag", ""),
                    "last_modified": resp.headers.get("Last-Modified") or meta.get("last_modified", ""),
                    "total_bytes": total_bytes,
                })
                _write_meta(meta_path, meta)

                downloaded = start_offset
                last_emit_ts = 0.0
                window_start_ts = time.monotonic()
                window_bytes = 0
                speed_bps = 0.0

                def _emit_now(cur_downloaded: int, force: bool = False, _total: int = total_bytes, _resumed: bool = resumed) -> None:
                    nonlocal last_emit_ts, window_start_ts, window_bytes, speed_bps
                    if on_progress is None:
                        return
                    now = time.monotonic()
                    if not force and (now - last_emit_ts) < emit_interval_sec:
                        return
                    elapsed = max(0.001, now - window_start_ts)
                    if elapsed >= 0.25 or force:
                        instant_speed = window_bytes / elapsed
                        speed_bps = instant_speed if speed_bps <= 0 else (0.4 * instant_speed + 0.6 * speed_bps)
                        window_start_ts = now
                        window_bytes = 0
                    last_emit_ts = now
                    pct = (cur_downloaded / _total * 100.0) if _total > 0 else 0.0
                    on_progress({
                        "downloaded_bytes": cur_downloaded,
                        "total_bytes": _total,
                        "progress": min(100.0, round(pct, 2)),
                        "speed_bps": int(speed_bps),
                        "resumed": _resumed,
                    })

                _emit_now(downloaded, force=True)
                with open(part_path, write_mode) as fh:
                    async for chunk in resp.content.iter_chunked(chunk_size):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        chunk_len = len(chunk)
                        downloaded += chunk_len
                        window_bytes += chunk_len
                        _emit_now(downloaded, force=False)
                    fh.flush()

                if total_bytes > 0 and downloaded < total_bytes:
                    raise aiohttp.ClientPayloadError(
                        f"Incomplete download: received {downloaded} of {total_bytes} bytes"
                    )

                _emit_now(downloaded, force=True)
                return {
                    "success": True,
                    "downloaded_bytes": downloaded,
                    "total_bytes": total_bytes or downloaded,
                    "resumed": resumed,
                }

        except asyncio.CancelledError:
            raise
        except aiohttp.ClientResponseError as exc:
            last_error = exc
            # Do not retry permanent 4xx errors other than 408/429
            if 400 <= exc.status < 500 and exc.status not in (408, 429):
                break
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            last_error = exc

        if attempt < max_retries - 1:
            delay = backoff_delays[min(attempt, len(backoff_delays) - 1)]
            logger.warning(
                "Download attempt %d/%d failed for %s (%s); retrying from %d bytes in %.1fs...",
                attempt + 1, max_retries, url, last_error,
                part_path.stat().st_size if part_path.is_file() else 0,
                delay,
            )
            await asyncio.sleep(delay)

    return {
        "success": False,
        "error": str(last_error) if last_error else "Download failed",
        "downloaded_bytes": part_path.stat().st_size if part_path.is_file() else 0,
    }
