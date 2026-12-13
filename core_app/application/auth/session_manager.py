import logging
import os
import threading
from telethon.sessions import StringSession
from core_app.core.settings_manager import SettingsManager
from core_app.migrations import migrate_secure_file_if_legacy

logger = logging.getLogger(__name__)
_SESSION_LOCK = threading.RLock()


class SessionManager:
    """
    Manages the secure storage and retrieval of Telegram sessions.
    Encrypts the session string using hardware-bound keys to prevent session hijacking.
    """

    @staticmethod
    def get_session_path(api_id: int) -> str:
        """Validate numeric api_id and resolve the session path inside the active settings directory."""
        if isinstance(api_id, bool):
            raise ValueError("Invalid api_id type: bool")
        api_id_int = int(api_id)
        if api_id_int <= 0:
            raise ValueError(f"Invalid api_id value: {api_id}")
        base_dir = SettingsManager().settings_dir
        return os.path.join(base_dir, f"user_{api_id_int}.session.enc")

    @staticmethod
    def load_session(api_id: int) -> StringSession:
        """
        Loads and decrypts the session from disk.
        Returns a new StringSession if no file exists or decryption fails.
        """
        with _SESSION_LOCK:
            try:
                path = SessionManager.get_session_path(api_id)
            except (TypeError, ValueError) as exc:
                logger.error(f"Invalid api_id passed to load_session: {exc}")
                return StringSession()

            if not os.path.exists(path):
                logger.info(f"No encrypted session found at {path}. Starting fresh.")
                return StringSession()

            try:
                # Migration hook handles v2.0.0 legacy decrypt + seamless rewrap to current format.
                data = migrate_secure_file_if_legacy(path, str(api_id))
                if data and 'session_string' in data:
                    logger.info("Session loaded and decrypted successfully.")
                    return StringSession(data['session_string'])
                logger.warning("Session decryption failed or invalid format. Starting fresh.")
                return StringSession()
            except OSError as exc:
                logger.error(f"I/O error reading session file {path}: {exc}", exc_info=True)
                return StringSession()
            except Exception as exc:
                logger.error(f"Error loading session: {exc}", exc_info=True)
                return StringSession()

    @staticmethod
    def save_session(session, api_id: int) -> bool:
        """Encrypt and atomically persist the current session state to disk."""
        from core_app.core import crypto_handler
        import uuid

        with _SESSION_LOCK:
            tmp_path = None
            try:
                # StringSession.save() returns the auth key string
                session_string = session.save()
                if not session_string:
                    logger.warning("Session string is empty, skipping save.")
                    return False

                data = {'session_string': session_string}
                encrypted_data = crypto_handler.encrypt_secure_data(data, str(api_id))

                path = SessionManager.get_session_path(api_id)
                parent_dir = os.path.dirname(os.path.abspath(path))
                os.makedirs(parent_dir, exist_ok=True)
                tmp_path = os.path.join(parent_dir, f".{os.path.basename(path)}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}")

                with open(tmp_path, 'w', encoding='utf-8') as f:
                    f.write(encrypted_data)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, path)
                tmp_path = None

                logger.info(f"Session saved securely to {path}")
                return True
            except Exception as exc:
                logger.error(f"Error saving session: {exc}", exc_info=True)
                return False
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
