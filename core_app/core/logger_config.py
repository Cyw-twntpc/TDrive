import logging
import os
import datetime
import glob
import json
import threading
from typing import Optional

from core_app.core.utils import get_logs_dir

LOG_DIR: Optional[str] = None
MAX_LOG_FILES = 5
_ACTIVE_DEBUG_LOG_PATH: Optional[str] = None


def get_default_log_dir() -> str:
    """Return the default writable log directory resolved lazily from runtime paths."""
    return str(get_logs_dir())


def resolve_log_dir() -> str:
    """Return LOG_DIR when explicitly overridden, otherwise resolve the default log directory."""
    if LOG_DIR is not None:
        return str(LOG_DIR)
    return get_default_log_dir()


def get_active_log_path() -> Optional[str]:
    """Return the active session's full DEBUG JSONL log path, or the newest non-info log."""
    if _ACTIVE_DEBUG_LOG_PATH and os.path.isfile(_ACTIVE_DEBUG_LOG_PATH):
        return _ACTIVE_DEBUG_LOG_PATH

    log_dir = resolve_log_dir()
    if not log_dir or not os.path.isdir(log_dir):
        return None

    candidates = []
    for path in glob.glob(os.path.join(log_dir, "tdrive_*.json.log")):
        if path.endswith("_info.json.log"):
            continue
        try:
            if os.path.isfile(path):
                candidates.append((os.path.getmtime(path), path))
        except OSError:
            continue

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


class JSONFormatter(logging.Formatter):
    def format(self, record):
        log_object = {
            "timestamp": datetime.datetime.fromtimestamp(record.created).strftime('%m-%d %H:%M:%S'),
            "level": record.levelname,
            "name": record.name,
            "message": record.getMessage()
        }
        if record.exc_info and record.exc_info[0]:
            log_object["exception"] = self.formatException(record.exc_info)
        elif record.exc_text:
            log_object["exception"] = record.exc_text
        return json.dumps(log_object, ensure_ascii=False)


class OneTimeFilter(logging.Filter):
    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()
        self.seen_loggers = set()

    def filter(self, record):
        # Apply filter only to noisy file parsing modules
        if record.name.startswith(('pypdf', 'PIL', 'mutagen')):
            if record.levelno >= logging.WARNING:
                # Group by logger name (e.g. pypdf._reader) to allow 1 warning per module
                with self._lock:
                    if record.name not in self.seen_loggers:
                        self.seen_loggers.add(record.name)
                        return True
                    return False
        return True


def setup_logging():
    log_dir = resolve_log_dir()
    os.makedirs(log_dir, exist_ok=True)

    try:
        existing_logs = sorted(glob.glob(os.path.join(log_dir, 'tdrive_*.log')))
        if len(existing_logs) >= MAX_LOG_FILES:
            logs_to_delete = existing_logs[:len(existing_logs) - MAX_LOG_FILES + 1]
            for old_log in logs_to_delete:
                os.remove(old_log)
    except OSError as e:
        logging.warning("Failed to remove old log file: %s", e)

    timestamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG)

    json_formatter = JSONFormatter()
    console_formatter = logging.Formatter(
        '%(asctime)s - %(levelname)s - %(name)s - %(message)s',
        datefmt='%m-%d %H:%M:%S'
    )

    # Handler 1: Debug full log (captures all DEBUG+)
    global _ACTIVE_DEBUG_LOG_PATH
    debug_filename = os.path.join(log_dir, f'tdrive_{timestamp}.json.log')
    _ACTIVE_DEBUG_LOG_PATH = debug_filename
    file_handler = logging.FileHandler(debug_filename, encoding='utf-8')
    file_handler.setFormatter(json_formatter)
    root_logger.addHandler(file_handler)

    # Handler 2: Info-only log (captures INFO+)
    info_filename = os.path.join(log_dir, f'tdrive_{timestamp}_info.json.log')
    info_file_handler = logging.FileHandler(info_filename, encoding='utf-8')
    info_file_handler.setFormatter(json_formatter)
    info_file_handler.setLevel(logging.INFO)
    root_logger.addHandler(info_file_handler)

    # Handler 3: Console output (INFO level)
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(console_formatter)
    console_handler.setLevel(logging.INFO)
    root_logger.addHandler(console_handler)

    logging.getLogger('telethon').setLevel(logging.ERROR)
    logging.getLogger('asyncio').setLevel(logging.ERROR)
    logging.getLogger('geventwebsocket').setLevel(logging.ERROR)
    logging.getLogger('qasync').setLevel(logging.ERROR)

    # Attach filter to handlers so records propagated from child loggers are filtered
    one_time_filter = OneTimeFilter()
    file_handler.addFilter(one_time_filter)
    info_file_handler.addFilter(one_time_filter)
    console_handler.addFilter(one_time_filter)
    root_logger.addFilter(one_time_filter)

    root_logger.info("Logging initialized. Debug: %s | Info: %s", debug_filename, info_filename)
