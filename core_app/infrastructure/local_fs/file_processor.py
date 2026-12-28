import ctypes
import logging
import os
import re
import threading
from typing import Generator, Any, Set, Optional
from core_app.core import crypto_handler as cr
from core_app.migrations import decrypt_with_migrations

if os.name == 'nt':
    import msvcrt

logger = logging.getLogger(__name__)

# Windows NTFS FSCTL_SET_SPARSE control code for zero-overhead logical pre-allocation.
_FSCTL_SET_SPARSE = 0x000900C4

# The size of each file chunk in bytes.
CHUNK_SIZE = int(1024 * 1024 * 8)

# Video container extensions whose head and tail chunks use progressive 512 KB sub-block framing.
VIDEO_SUBBLOCK_EXTENSIONS: frozenset[str] = frozenset({
    ".mp4", ".m4v", ".mkv", ".webm", ".avi", ".mov", ".wmv", ".flv", ".ts", ".mts", ".m2ts",
})


def resolve_video_subblock_parts(
    file_path: str, total_size: int, chunk_size: int = CHUNK_SIZE
) -> Set[int]:
    """Return 1-based head/tail part numbers that should use sub-block framing for videos."""
    if not file_path or total_size <= 0 or chunk_size <= 0:
        return set()
    ext = os.path.splitext(file_path)[1].lower()
    if ext not in VIDEO_SUBBLOCK_EXTENSIONS:
        return set()
    total_parts = (int(total_size) + int(chunk_size) - 1) // int(chunk_size)
    if total_parts <= 0:
        return set()
    return {1, total_parts}


def compute_completed_parts_bytes(
    completed_parts,
    total_size: Optional[int] = None,
    chunk_size: int = CHUNK_SIZE,
) -> int:
    """Compute exact transferred byte count for 1-based completed part identifiers.

    Accepts ints, tuples/lists whose first item is ``part_num``, or dicts with a
    ``part_num`` key. When ``total_size`` is known, the final partial chunk is
    counted at its actual byte length instead of assuming a full ``chunk_size``.
    """
    if not completed_parts or chunk_size <= 0:
        return 0

    part_nums: Set[int] = set()
    for item in completed_parts:
        raw = None
        if isinstance(item, int) and not isinstance(item, bool):
            raw = item
        elif isinstance(item, (list, tuple)) and item:
            raw = item[0]
        elif isinstance(item, dict):
            raw = item.get("part_num")
        try:
            num = int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            num = 0
        if num >= 1:
            part_nums.add(num)

    if not part_nums:
        return 0

    if total_size is None:
        return len(part_nums) * chunk_size

    if total_size <= 0:
        return 0

    total_parts = (total_size + chunk_size - 1) // chunk_size
    last_chunk_size = (total_size % chunk_size) or chunk_size
    total = 0
    for p in part_nums:
        if p == total_parts:
            total += last_chunk_size
        elif 1 <= p < total_parts:
            total += chunk_size
    return min(total_size, total)


def stream_split_and_encrypt(
    file_path: str,
    key: bytes,
    completed_parts: Optional[Set[int]] = None,
    *,
    subblock_part_nums: Optional[Set[int]] = None,
) -> Generator[tuple[int, bytes], Any, None]:
    """Reads file stream, encrypts chunks, yields (part_num, bytes). Skips completed parts."""
    if completed_parts is None:
        completed_parts = set()

    logger.debug(f"Starting stream split for '{file_path}'. Skipping parts: {len(completed_parts)}")
    
    with open(file_path, 'rb') as f_in:
        i = 1
        produced_any_chunk = False
        while True:
            if i in completed_parts:
                f_in.seek(CHUNK_SIZE, 1)
                i += 1
                continue

            chunk = f_in.read(CHUNK_SIZE)
            if not chunk:
                break
            
            produced_any_chunk = True
            if subblock_part_nums and i in subblock_part_nums:
                yield i, cr.encrypt_subblocked(chunk, key)
            else:
                yield i, cr.encrypt(chunk, key)
            i += 1

        if not produced_any_chunk and not completed_parts:
            # Handle empty file: yield one empty encrypted block
            logger.debug(f"File '{file_path}' is empty. Generating empty encrypted block.")
            yield 1, cr.encrypt(b'', key)

    logger.debug(f"Finished stream splitting for '{file_path}'.")

def decrypt_subblock_and_write(
    ciphertext_frame: bytes,
    key: bytes,
    subblock_index: int,
    expected_plain_len: int,
    offset: int,
    file_handle: Any,
    write_lock: Optional[threading.Lock] = None,
) -> int:
    """Decrypt one TD512 sub-block frame and write plaintext directly at offset under write_lock."""
    plaintext = cr.decrypt_subblock_frame_bytes(
        ciphertext_frame, key, subblock_index, expected_plain_len
    )
    if write_lock is not None:
        with write_lock:
            file_handle.seek(offset)
            file_handle.write(plaintext)
    else:
        file_handle.seek(offset)
        file_handle.write(plaintext)
    return len(plaintext)


def decrypt_bytes_and_write(
    encrypted_bytes: bytes,
    output_path: str,
    key: bytes,
    offset: int,
    file_handle: Optional[Any] = None,
    write_lock: Optional[threading.Lock] = None,
    file_hash: Optional[str] = None,
):
    """Decrypts bytes (via centralized migration hooks) and writes to offset in output_file."""
    try:
        key_args = (file_hash[:32], file_hash[-32:]) if file_hash else ()
        decrypted_content = decrypt_with_migrations(encrypted_bytes, key, "file_chunk", *key_args)

        if file_handle is not None:
            if write_lock is not None:
                with write_lock:
                    file_handle.seek(offset)
                    file_handle.write(decrypted_content)
            else:
                file_handle.seek(offset)
                file_handle.write(decrypted_content)
        else:
            with open(output_path, 'r+b') as f_out:
                f_out.seek(offset)
                f_out.write(decrypted_content)
    except IOError as e:
        raise IOError(f"An error occurred while writing to output file '{output_path}': {e}") from e

_INVALID_FILENAME_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}


def sanitize_local_filename(name: str, fallback: str = "unnamed") -> str:
    """Sanitize a single path segment for safe Windows/POSIX local filesystem creation."""
    raw = str(name or "").strip()
    sanitized = _INVALID_FILENAME_CHARS_RE.sub("_", raw).rstrip(". ").strip()
    if not sanitized or sanitized in {".", ".."}:
        sanitized = fallback
    stem = sanitized.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        sanitized = f"_{sanitized}"
    return sanitized


def safe_join_under_root(root_dir: str, relative_path: str) -> str:
    """Safely join a cloud relative path beneath root_dir, blocking traversal attempts."""
    rel = str(relative_path or "").strip()
    drive, _ = os.path.splitdrive(rel)
    if drive or rel.startswith(("/", "\\")):
        raise ValueError(f"Absolute or drive-prefixed relative path rejected: {relative_path!r}")
    parts = [seg for seg in rel.replace("\\", "/").split("/") if seg and seg != "."]
    if any(seg == ".." for seg in parts):
        raise ValueError(f"Path traversal segment rejected: {relative_path!r}")
    sanitized_parts = [sanitize_local_filename(seg) for seg in parts]
    root_abs = os.path.abspath(root_dir)
    candidate = os.path.abspath(os.path.join(root_abs, *sanitized_parts))
    if os.path.commonpath([root_abs, candidate]) != root_abs:
        raise ValueError(f"Resolved path escapes target directory: {relative_path!r}")
    return candidate


def get_unique_filepath(directory: str, filename: str, reserved_paths: Optional[Set[str]] = None) -> str:
    """Generates unique path by appending (N) if file, .tdrive.part, or reserved path exists."""
    safe_name = sanitize_local_filename(filename)
    base_name, ext = os.path.splitext(safe_name)
    counter = 0
    unique_filename = safe_name
    final_path = os.path.join(directory, unique_filename)

    while (
        os.path.exists(final_path)
        or os.path.exists(f"{final_path}.tdrive.part")
        or (reserved_paths is not None and os.path.normcase(os.path.abspath(final_path)) in reserved_paths)
    ):
        counter += 1
        unique_filename = f"{base_name} ({counter}){ext}"
        final_path = os.path.join(directory, unique_filename)

    if reserved_paths is not None:
        reserved_paths.add(os.path.normcase(os.path.abspath(final_path)))
    return final_path


def get_unique_dirpath(directory: str, folder_name: str, reserved_paths: Optional[Set[str]] = None) -> str:
    """Generates unique directory path by appending (N) if needed."""
    safe_name = sanitize_local_filename(folder_name, fallback="folder")
    counter = 0
    unique_name = safe_name
    final_path = os.path.join(directory, unique_name)

    while (
        os.path.exists(final_path)
        or (reserved_paths is not None and os.path.normcase(os.path.abspath(final_path)) in reserved_paths)
    ):
        counter += 1
        unique_name = f"{safe_name} ({counter})"
        final_path = os.path.join(directory, unique_name)

    if reserved_paths is not None:
        reserved_paths.add(os.path.normcase(os.path.abspath(final_path)))
    return final_path

def prepare_download_file(file_path: str, expected_size: int):
    """Pre-allocates file with zeros or checks existing size for resume."""
    os.makedirs(os.path.dirname(file_path), exist_ok=True)
    
    if os.path.exists(file_path):
        current_size = os.path.getsize(file_path)
        if current_size == expected_size:
            logger.info(f"File '{file_path}' exists with correct size ({expected_size} bytes). Ready for resume.")
            return
        else:
            logger.warning(f"File '{file_path}' exists but size mismatch ({current_size} vs {expected_size}). Resetting file for full download.")
            # If size mismatch, truncate to 0 and re-create for a fresh download.
            with open(file_path, 'wb') as f:
                f.truncate(0)
    
    try:
        with open(file_path, 'wb') as f:
            if expected_size > 0:
                sparse_ok = False
                if os.name == 'nt':
                    try:
                        get_osfhandle = getattr(msvcrt, "get_osfhandle", None)
                        windll = getattr(ctypes, "windll", None)
                        if get_osfhandle is None or windll is None:
                            raise OSError("Windows sparse file APIs unavailable")
                        handle = get_osfhandle(f.fileno())
                        bytes_returned = ctypes.c_ulong(0)
                        if windll.kernel32.DeviceIoControl(
                            handle, _FSCTL_SET_SPARSE, None, 0, None, 0, ctypes.byref(bytes_returned), None
                        ):
                            f.truncate(expected_size)
                            sparse_ok = True
                    except Exception as sparse_exc:
                        logger.debug(f"Sparse file allocation unavailable for '{file_path}': {sparse_exc}")
                if not sparse_ok:
                    f.seek(expected_size - 1)
                    f.write(b'\0')
        logger.info(f"Pre-allocated file '{file_path}' with size {expected_size}.")
    except IOError as e:
        logger.error(f"Failed to prepare download file '{file_path}': {e}")
        raise

def write_chunk_to_file(file_path: str, offset: int, data: bytes):
    """Writes a byte chunk to a specific offset in a file (Thread-safe)."""
    try:
        with open(file_path, 'r+b') as f_out:
            f_out.seek(offset)
            f_out.write(data)
    except IOError as e:
        logger.error(f"Failed to write chunk to {file_path} at offset {offset}: {e}")
        raise