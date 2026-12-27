import logging
import logging.handlers
import os
import datetime
import glob
import json
import threading
from typing import Optional

from core_app.core.utils import get_logs_dir

LOG_DIR: Optional[str] = None
MAX_LOG_FILES = 5
HEALTH_LOG_FILENAME = "health.json.log"
HEALTH_LOG_MAX_BYTES = 5 * 1024 * 1024
HEALTH_LOG_BACKUP_COUNT = 3
_HEALTH_LOGGER_NAME = "tdrive.health"
_HEALTH_LOGGER_LOCK = threading.Lock()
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


def _is_health_handler(handler: logging.Handler) -> bool:
    """Return True when the handler is the dedicated health log rotating handler."""
    return bool(getattr(handler, "_tdrive_health_handler", False))


def get_health_logger() -> logging.Logger:
    """Return the dedicated JSON health logger writing to ``health.json.log``."""
    logger = logging.getLogger(_HEALTH_LOGGER_NAME)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    target_path = os.path.abspath(os.path.join(resolve_log_dir(), HEALTH_LOG_FILENAME))

    with _HEALTH_LOGGER_LOCK:
        matching_handlers = []
        for handler in list(logger.handlers):
            if _is_health_handler(handler):
                handler_path = getattr(handler, "baseFilename", None)
                if handler_path and os.path.abspath(handler_path) == target_path:
                    matching_handlers.append(handler)
                else:
                    logger.removeHandler(handler)
                    try:
                        handler.close()
                    except Exception:
                        pass
            else:
                # Keep the health logger isolated from foreign handlers.
                logger.removeHandler(handler)
                try:
                    handler.close()
                except Exception:
                    pass

        # Drop duplicate matching handlers so calls never duplicate log lines.
        if len(matching_handlers) > 1:
            for extra in matching_handlers[1:]:
                logger.removeHandler(extra)
                try:
                    extra.close()
                except Exception:
                    pass
            matching_handlers = matching_handlers[:1]

        if not matching_handlers:
            log_dir = os.path.dirname(target_path)
            os.makedirs(log_dir, exist_ok=True)
            handler = logging.handlers.RotatingFileHandler(
                target_path,
                maxBytes=HEALTH_LOG_MAX_BYTES,
                backupCount=HEALTH_LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
            handler.setFormatter(JSONFormatter())
            handler.setLevel(logging.DEBUG)
            setattr(handler, "_tdrive_health_handler", True)
            logger.addHandler(handler)
    return logger


def reset_health_logger() -> None:
    """Close and remove all handlers of the dedicated health logger (test teardown)."""
    logger = logging.getLogger(_HEALTH_LOGGER_NAME)
    with _HEALTH_LOGGER_LOCK:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass
        logger.propagate = False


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
        # The dedicated rotating health log (health.json.log*) is excluded from MAX_LOG_FILES.
        existing_logs = [
            path for path in sorted(glob.glob(os.path.join(log_dir, 'tdrive_*.log')))
            if os.path.basename(path) != HEALTH_LOG_FILENAME
            and not os.path.basename(path).startswith(f"{HEALTH_LOG_FILENAME}.")
        ]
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
