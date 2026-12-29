import logging
import os
import json
import asyncio
import base64
import io
import shutil
import time
import aiohttp
from telethon import TelegramClient
from telethon.errors import (
    ApiIdInvalidError,
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    PhoneNumberInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession
from core_app.core.errors import ErrorCode

from typing import TYPE_CHECKING, Dict, Any, Optional, Callable

if TYPE_CHECKING:
    from core_app.core.shared_state import SharedState

from core_app.core import utils
from core_app.core import crypto_handler
from core_app.infrastructure.telegram import telegram_comms
from core_app.application.auth.session_manager import SessionManager
from core_app.migrations import decrypt_secure_data_compat, migrate_info_json_if_legacy


logger = logging.getLogger(__name__)

_IP_GEO_PROVIDERS = (
    ("https://api.country.is/", "country"),
    ("https://ipwho.is/", "country_code"),
    ("https://ipapi.co/json/", "country_code"),
)


def _extract_country_code(payload: Any, key: str) -> Optional[str]:
    """Extract and validate an ISO 3166-1 alpha-2 country code from a JSON payload."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get(key)
    if not isinstance(raw, str):
        return None
    code = raw.strip().upper()
    if len(code) == 2 and code.isascii() and code.isalpha():
        return code
    return None


class AuthService:
    def __init__(self, shared_state: "SharedState", *, init_timeout: float = 45.0):
        self.shared_state = shared_state
        self._init_timeout: float = init_timeout
        self._cached_ip_country: Optional[str] = None
        self._client_lock: Optional[asyncio.Lock] = None
        self._client_lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._qr_wait_task: Optional[asyncio.Task] = None
        self._qr_wait_generation: int = 0

    def _sync_hub_main_client(self, client: Any) -> None:
        """Mirror main client mutations into TelegramClientHub when wired."""
        hub = getattr(self.shared_state, "client_hub", None)
        if hub is not None and callable(getattr(hub, "attach_main_client", None)):
            hub.attach_main_client(client)
        # Side-channel for the db password loaded by _get_saved_api_credentials (keeps 2-tuple API).
        self._last_saved_db_password: Optional[str] = None

    def _get_client_lock(self) -> asyncio.Lock:
        """Return an asyncio lock bound to the active event loop to serialize client transitions."""
        loop = asyncio.get_running_loop()
        if self._client_lock is None or self._client_lock_loop is not loop:
            self._client_lock = asyncio.Lock()
            self._client_lock_loop = loop
        return self._client_lock

    async def _cancel_qr_wait_task(self) -> None:
        """Invalidate and cancel any active QR login wait task before client teardown or refresh."""
        # Bump generation first so any unawaited/mocked task or in-flight callback becomes stale immediately.
        self._qr_wait_generation += 1
        task = self._qr_wait_task
        self._qr_wait_task = None
        if task is not None and hasattr(task, "done") and not task.done():
            task.cancel()
            if isinstance(task, asyncio.Future) and task.get_loop() is asyncio.get_running_loop():
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception as exc:
                    logger.debug(f"Ignored exception while cancelling stale QR wait task: {exc}")

    # --- Credential Management ---

    def _get_saved_credentials_full(self) -> tuple[Optional[int], Optional[str], Optional[str]]:
        """Read saved api_id, api_hash, and optional cloud DB password from encrypted info.json."""
        try:
            info_path = "./file/user_data/info.json"
            if not os.path.exists(info_path):
                logger.info("Local credentials file 'info.json' not found.")
                return None, None, None

            # Migration hook: decrypt (with v2.0.0 fallback) and atomically rewrap legacy payloads.
            api_id, decrypted_data = migrate_info_json_if_legacy(info_path)
            if api_id is not None and decrypted_data:
                logger.info("Successfully loaded and decrypted API credentials from local storage.")
                raw_db_password = decrypted_data.get("db_encryption_password")
                db_password = raw_db_password if isinstance(raw_db_password, str) and raw_db_password else None
                return api_id, decrypted_data.get("api_hash"), db_password
            else:
                logger.warning("Failed to decrypt local API credentials.")
                return None, None, None
        except Exception as e:
            logger.error(f"An unexpected error occurred while reading credentials: {e}", exc_info=True)
            return None, None, None

    def _get_saved_api_credentials(self) -> tuple[Optional[int], Optional[str]]:
        api_id, api_hash, db_password = self._get_saved_credentials_full()
        self._last_saved_db_password = db_password
        return api_id, api_hash

    def _build_secure_data_payload(self, api_id_str: str) -> dict:
        """Assemble the secret payload for info.json, preserving group_id and current DB password."""
        secure_data: Dict[str, Any] = {"api_hash": self.shared_state.api_hash}

        if os.path.exists("./file/user_data/info.json"):
            try:
                with open("./file/user_data/info.json", "r", encoding="utf-8") as f:
                    current_info = json.load(f)
                existing_blob = current_info.get("secure_data_blob")
                decrypted_blob = decrypt_secure_data_compat(existing_blob, api_id_str) if existing_blob else None
                if decrypted_blob and "group_id" in decrypted_blob:
                    secure_data["group_id"] = decrypted_blob["group_id"]
            except (json.JSONDecodeError, TypeError, OSError):
                logger.warning("Could not read existing info.json, it will be overwritten.")

        db_password = getattr(self.shared_state, "db_encryption_password", None)
        if db_password:
            secure_data["db_encryption_password"] = db_password

        return secure_data

    def _write_credentials_file(self, *, save_session: bool) -> None:
        """Encrypt and atomically rewrite info.json so concurrent readers never see partial JSON."""
        os.makedirs("./file/user_data", exist_ok=True)
        api_id_str = str(self.shared_state.api_id)
        secure_data = self._build_secure_data_payload(api_id_str)
        encrypted_blob = crypto_handler.encrypt_secure_data(secure_data, api_id_str)
        final_info = {"api_id": self.shared_state.api_id, "secure_data_blob": encrypted_blob}

        info_path = "./file/user_data/info.json"
        tmp_path = info_path + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(final_info, f)
            os.replace(tmp_path, info_path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        logger.info("API credentials have been successfully encrypted and saved.")

        # Trigger session save on credential update
        if (
            save_session
            and self.shared_state.client
            and self.shared_state.client.session
            and self.shared_state.api_id is not None
        ):
            SessionManager.save_session(self.shared_state.client.session, self.shared_state.api_id)

    def _save_api_credentials(self):
        try:
            self._write_credentials_file(save_session=True)
        except Exception as e:
            logger.error(f"Failed to save credentials: {e}", exc_info=True)

    def save_db_encryption_password(self, password: Optional[str]) -> bool:
        """Update the active DB password and atomically persist it in encrypted info.json."""
        self.shared_state.db_encryption_password = password if password else None
        try:
            self._write_credentials_file(save_session=False)
            return True
        except Exception as e:
            logger.error(f"Failed to persist DB encryption password: {e}", exc_info=True)
            return False

    # --- Core Authentication Logic ---

    async def check_startup_login(self) -> Dict[str, Any]:
        from core_app.core.test_mode import get_active_test_mode

        active_test = get_active_test_mode()
        if active_test is not None:
            return await self._startup_login_test_mode(active_test)

        self._last_saved_db_password = None
        api_id, api_hash = await asyncio.to_thread(self._get_saved_api_credentials)
        self.shared_state.db_encryption_password = self._last_saved_db_password
        if not (api_id and api_hash):
            if not utils.has_network_connectivity():
                logger.warning("Startup aborted: no network connectivity detected (no saved credentials).")
                return {"logged_in": False, "network_error": True, "error_code": ErrorCode.CONNECTION_FAILED}
            logger.info("No saved API credentials found. Login required.")
            return {"logged_in": False}

        session = await asyncio.to_thread(SessionManager.load_session, api_id)
        client = TelegramClient(session, api_id, api_hash)

        try:
            connect_backoff = (0.5, 1.0)
            for attempt in range(3):
                try:
                    await client.connect()
                    break
                except (ConnectionError, OSError, asyncio.TimeoutError) as conn_err:
                    if attempt >= 2:
                        raise
                    logger.warning(
                        f"Transient network error during startup connect (attempt {attempt + 1}/3): {conn_err}"
                    )
                    await asyncio.sleep(connect_backoff[attempt])
            if await client.is_user_authorized():
                logger.info("Valid session detected. Proceeding with startup initialization.")
                self.shared_state.client = client
                self._sync_hub_main_client(client)
                self.shared_state.api_id = api_id
                self.shared_state.api_hash = api_hash
                self.shared_state.is_logged_in = True

                init_result = await self.initialize_drive()
                if init_result.get("success"):
                    logger.info("Startup initialization complete.")
                    return {"logged_in": True}
                else:
                    logger.warning("Session is valid but drive initialization failed. Redirecting to login.")
                    active_client = self.shared_state.client
                    if active_client and active_client is not client and active_client.is_connected():
                        await utils.safe_disconnect_client(active_client)
                    if client and client.is_connected():
                        await utils.safe_disconnect_client(client)
                    self.shared_state.client = None
                    self._sync_hub_main_client(None)
                    self.shared_state.is_logged_in = False
                    return {"logged_in": False, "expired_session": True, "api_id": api_id, "api_hash": api_hash}
            else:
                logger.info("Session is invalid or expired. Re-login required.")
                await utils.safe_disconnect_client(client)
                return {"logged_in": False, "expired_session": True, "api_id": api_id, "api_hash": api_hash}
        except Exception as e:
            logger.error(f"Error during startup check: {e}", exc_info=True)
            active_client = self.shared_state.client
            if active_client and active_client is not client and active_client.is_connected():
                await utils.safe_disconnect_client(active_client)
            if client and client.is_connected():
                await utils.safe_disconnect_client(client)
            self.shared_state.client = None
            self._sync_hub_main_client(None)
            self.shared_state.is_logged_in = False
            if utils.is_network_disconnect_error(e):
                logger.warning("Startup login aborted due to network connectivity failure.")
                return {"logged_in": False, "network_error": True, "error_code": ErrorCode.CONNECTION_FAILED}
            if api_id and api_hash:
                return {"logged_in": False, "expired_session": True, "api_id": api_id, "api_hash": api_hash}
            return {"logged_in": False}

    async def _startup_login_test_mode(self, runtime: Any) -> Dict[str, Any]:
        """Bypass Telegram login in Test Mode, attach mock client, and seed demo data once."""
        from core_app.infrastructure.database.main_db.database import DatabaseConnection
        from core_app.infrastructure.telegram.mock_backend import (
            ensure_drive_samples,
            ensure_telegram_browser_samples,
        )

        store = runtime.get_store()
        ensure_telegram_browser_samples(store, runtime.config)
        client = runtime.create_main_client()
        await client.connect()

        self.shared_state.client = client
        self._sync_hub_main_client(client)
        self.shared_state.api_id = runtime.config.account.api_id
        self.shared_state.api_hash = runtime.config.account.api_hash
        self.shared_state.is_logged_in = True

        init_result = await self.initialize_drive()
        if not init_result.get("success"):
            logger.error("Test Mode drive initialization failed: %s", init_result)
            return {"logged_in": False, "error_code": init_result.get("error_code", ErrorCode.DRIVE_INITIALIZATION_FAILED)}

        thumb_mgr = getattr(self.shared_state, "thumb_manager", None)
        if thumb_mgr is None:
            from core_app.application.file_system.thumbnail.manager import ThumbnailManager

            thumb_mgr = ThumbnailManager()
        await ensure_drive_samples(
            shared_state=self.shared_state,
            db_handler=DatabaseConnection(),
            metadata_manager=self.shared_state.metadata_manager,
            thumb_manager=thumb_mgr,
            store=store,
            config=runtime.config,
        )
        logger.info("Test Mode startup login complete (sandbox=%s).", runtime.sandbox_root)
        return {"logged_in": True}

    async def verify_api_credentials(self, api_id: int, api_hash: str) -> Dict[str, Any]:
        async with self._get_client_lock():
            await self._cancel_qr_wait_task()
            from core_app.core.test_mode import get_active_test_mode

            active_test = get_active_test_mode()
            if active_test is not None:
                mock_client = active_test.create_main_client()
                await mock_client.connect()
                self.shared_state.client = mock_client
                self._sync_hub_main_client(mock_client)
                self.shared_state.api_id = api_id or active_test.config.account.api_id
                self.shared_state.api_hash = api_hash or active_test.config.account.api_hash
                return {"success": True, "authorized": False}

            client = None
            try:
                # Disconnect any previously attached client before creating a new session
                if self.shared_state.client:
                    try:
                        if self.shared_state.client.is_connected():
                            await utils.safe_disconnect_client(self.shared_state.client)
                    except Exception as disc_err:
                        logger.warning(
                            f"Failed to disconnect previous client during credential verification: {disc_err}"
                        )
                    finally:
                        self.shared_state.client = None
                        self._sync_hub_main_client(None)

                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, lambda: os.makedirs("./file/user_data", exist_ok=True))

                # Start with a fresh session for new login attempt
                session = StringSession()

                client = TelegramClient(session, api_id, api_hash)
                await client.connect()

                self.shared_state.client = client
                self._sync_hub_main_client(client)
                self.shared_state.api_id = api_id
                self.shared_state.api_hash = api_hash

                return {"success": True, "authorized": False}
            except ApiIdInvalidError:
                logger.warning(f"API credential verification failed for api_id: {api_id}")
                if client and client.is_connected():
                    await utils.safe_disconnect_client(client)
                return {"success": False, "error_code": ErrorCode.INVALID_API_CREDENTIALS}
            except Exception as e:
                logger.error(f"Connection failed during API credential verification: {e}", exc_info=True)
                if client and client.is_connected():
                    await utils.safe_disconnect_client(client)
                return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

    async def start_qr_login(self, event_callback: Callable) -> Dict[str, Any]:
        async with self._get_client_lock():
            await self._cancel_qr_wait_task()
            client = self.shared_state.client
            if not client or not client.is_connected():
                logger.warning("QR login requested, but client is not connected.")
                return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}

            try:
                import qrcode

                qr_login = await client.qr_login()

                qr = qrcode.QRCode(version=1, box_size=10, border=5)
                qr.add_data(qr_login.url)
                qr.make(fit=True)
                img = qr.make_image(fill_color="black", back_color="white")

                buffer = io.BytesIO()
                img.save(buffer, format="PNG")
                img_str = base64.b64encode(buffer.getvalue()).decode()

                generation = self._qr_wait_generation
                self._qr_wait_task = self.shared_state.create_background_task(
                    self._wait_for_qr_login(qr_login, event_callback, generation)
                )

                return {"success": True, "qr_url": f"data:image/png;base64,{img_str}"}
            except ApiIdInvalidError:
                logger.warning("QR code generation failed due to invalid API credentials.")
                return {"success": False, "error_code": ErrorCode.INVALID_API_CREDENTIALS}
            except Exception as e:
                logger.error(f"QR code generation failed: {e}", exc_info=True)
                return {"success": False, "error_code": ErrorCode.QR_GENERATION_FAILED}

    async def _wait_for_qr_login(self, qr_login, event_callback: Callable, generation: Optional[int] = None):
        """Await QR token acceptance and emit UI login events unless superseded or cancelled."""
        current_task = asyncio.current_task()
        try:
            await qr_login.wait()
            if generation is not None and generation != self._qr_wait_generation:
                logger.debug("Ignoring completed QR login event from stale generation.")
                return
            self.shared_state.is_logged_in = True
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self._save_api_credentials)
            event_callback({"status": "completed"})
        except SessionPasswordNeededError:
            if generation is not None and generation != self._qr_wait_generation:
                logger.debug("Ignoring 2FA password event from stale QR generation.")
                return
            event_callback({"status": "password_needed"})
        except asyncio.CancelledError:
            logger.debug("QR login wait task was cancelled.")
            return
        except asyncio.TimeoutError:
            if generation is not None and generation != self._qr_wait_generation:
                logger.debug("Ignoring QR login timeout from stale generation.")
                return
            logger.info("QR login token expired before being scanned.")
            event_callback({"status": "failed", "error_code": ErrorCode.INTERNAL_ERROR})
        except Exception as e:
            if generation is not None and generation != self._qr_wait_generation:
                logger.debug(f"Ignoring QR login error from stale generation: {type(e).__name__}: {e}")
                return
            logger.warning(f"Error during QR login wait: {type(e).__name__}: {e}")
            event_callback({"status": "failed", "error_code": ErrorCode.INTERNAL_ERROR})
        finally:
            if self._qr_wait_task is current_task:
                self._qr_wait_task = None

    async def detect_country_by_ip(self) -> Dict[str, Any]:
        """Detect the user's ISO 3166-1 alpha-2 country code from public IP providers."""
        from core_app.core.test_mode import is_test_mode_enabled

        if is_test_mode_enabled():
            return {"success": True, "country_code": "TW"}
        if self._cached_ip_country:
            return {"success": True, "country_code": self._cached_ip_country}

        timeout = aiohttp.ClientTimeout(total=3.0, connect=2.0)
        headers = {"User-Agent": "TDrive/1.0", "Accept": "application/json"}
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                for url, key in _IP_GEO_PROVIDERS:
                    try:
                        async with session.get(url) as resp:
                            if resp.status != 200:
                                logger.debug("IP geolocation provider %s returned status %s", url, resp.status)
                                continue
                            payload = await resp.json(content_type=None)
                            code = _extract_country_code(payload, key)
                            if code:
                                self._cached_ip_country = code
                                return {"success": True, "country_code": code}
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug("IP geolocation lookup failed for %s: %s", url, exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("IP geolocation session failed: %s", exc)

        return {"success": False, "country_code": ""}

    async def send_code_request(self, phone_number: str) -> Dict[str, Any]:
        async with self._get_client_lock():
            await self._cancel_qr_wait_task()
            client = self.shared_state.client
            if not client:
                logger.error("Client is not initialized.")
                return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}
            try:
                sent_code = await client.send_code_request(phone_number)
                self.shared_state.phone = phone_number
                self.shared_state.phone_code_hash = sent_code.phone_code_hash
                return {"success": True}
            except ApiIdInvalidError:
                logger.warning("API credentials invalid when sending verification code.")
                return {"success": False, "error_code": ErrorCode.INVALID_API_CREDENTIALS}
            except FloodWaitError as exc:
                logger.warning(f"FloodWait ({exc.seconds}s) while sending verification code to {phone_number}.")
                return {"success": False, "error_code": ErrorCode.FLOOD_WAIT_ERROR}
            except PhoneNumberInvalidError:
                logger.warning(f"Invalid phone number provided: {phone_number}")
                return {"success": False, "error_code": ErrorCode.PHONE_NUMBER_INVALID}
            except Exception as e:
                logger.error(f"Failed to send code to {phone_number}: {e}", exc_info=True)
                return {"success": False, "error_code": ErrorCode.SEND_CODE_FAILED}

    async def submit_verification_code(self, code: str) -> Dict[str, Any]:
        async with self._get_client_lock():
            client = self.shared_state.client
            if not client:
                logger.error("Client is not initialized.")
                return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}
            try:
                await client.sign_in(self.shared_state.phone, code, phone_code_hash=self.shared_state.phone_code_hash)
                self.shared_state.is_logged_in = True
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self._save_api_credentials)
                return {"success": True}
            except (PhoneCodeInvalidError, PhoneCodeExpiredError):
                logger.warning("An invalid or expired verification code was submitted.")
                return {"success": False, "error_code": ErrorCode.INVALID_VERIFICATION_CODE}
            except FloodWaitError as exc:
                logger.warning(f"FloodWait ({exc.seconds}s) while verifying code.")
                return {"success": False, "error_code": ErrorCode.FLOOD_WAIT_ERROR}
            except SessionPasswordNeededError:
                return {"success": True, "password_needed": True}
            except Exception as e:
                logger.error(f"Unknown error while submitting verification code: {e}", exc_info=True)
                return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

    async def submit_password(self, password: str) -> Dict[str, Any]:
        async with self._get_client_lock():
            client = self.shared_state.client
            if not client:
                logger.error("Client is not initialized.")
                return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}
            try:
                await client.sign_in(password=password)
                self.shared_state.is_logged_in = True
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self._save_api_credentials)
                return {"success": True}
            except PasswordHashInvalidError:
                logger.warning("An invalid 2FA password was submitted.")
                return {"success": False, "error_code": ErrorCode.INVALID_PASSWORD}
            except FloodWaitError as exc:
                logger.warning(f"FloodWait ({exc.seconds}s) while verifying 2FA password.")
                return {"success": False, "error_code": ErrorCode.FLOOD_WAIT_ERROR}
            except Exception as e:
                logger.error(f"Unknown error while submitting password: {e}", exc_info=True)
                return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

    async def reset_client_for_new_login_method(self) -> Dict[str, bool]:
        async with self._get_client_lock():
            await self._cancel_qr_wait_task()
            from core_app.core.test_mode import get_active_test_mode

            active_test = get_active_test_mode()
            if active_test is not None:
                mock_client = active_test.create_main_client()
                await mock_client.connect()
                self.shared_state.client = mock_client
                self._sync_hub_main_client(mock_client)
                return {"success": True}

            new_client = None
            try:
                if self.shared_state.client:
                    try:
                        if self.shared_state.client.is_connected():
                            await utils.safe_disconnect_client(self.shared_state.client)
                    finally:
                        self.shared_state.client = None
                        self._sync_hub_main_client(None)

                api_id = self.shared_state.api_id
                api_hash = self.shared_state.api_hash
                if not (api_id and api_hash):
                    logger.warning("Cannot reset client: api_id or api_hash is missing.")
                    return {"success": False}

                # Use fresh StringSession
                session = StringSession()

                new_client = TelegramClient(session, api_id, api_hash)
                await new_client.connect()
                self.shared_state.client = new_client
                self._sync_hub_main_client(new_client)
                logger.info("Client has been reset for a new login method.")
                return {"success": True}
            except Exception as e:
                if new_client and new_client.is_connected():
                    try:
                        await utils.safe_disconnect_client(new_client)
                    except Exception as disc_err:
                        logger.warning(f"Failed to disconnect partial client after reset error: {disc_err}")
                logger.error(f"An error occurred while resetting the client: {e}", exc_info=True)
                return {"success": False}

    @staticmethod
    async def _await_if_coro(val):
        if asyncio.iscoroutine(val) or hasattr(val, "__await__"):
            return await val
        return val

    async def _discover_and_mute_storage_groups(self, client) -> list:
        """Scan or initialize storage groups, mute them, and configure SharedState group mappings."""
        groups = await self._await_if_coro(telegram_comms.get_all_tdrive_groups(self.shared_state))
        if not isinstance(groups, list) or not groups:
            primary_id = await self._await_if_coro(telegram_comms.get_group_id(self.shared_state))
            groups = (
                [(1, primary_id, "TDrive")] if isinstance(primary_id, int) and not isinstance(primary_id, bool) else []
            )
        if not isinstance(groups, list) or not groups:
            return []

        mute_tasks = [
            self._await_if_coro(telegram_comms._ensure_permanently_muted(self.shared_state, tg_id))
            for _idx, tg_id, _name in groups
        ]
        if mute_tasks:
            await asyncio.gather(*mute_tasks, return_exceptions=True)

        active_idx, active_tg_id, _ = max(groups, key=lambda x: x[0])
        self.shared_state.group_id_map = {idx: tg_id for idx, tg_id, _ in groups}
        self.shared_state.active_group_index = active_idx
        self.shared_state.group_id = active_tg_id

        msg_count = await self._await_if_coro(telegram_comms.get_group_message_count(client, active_tg_id))
        self.shared_state.current_group_msg_count = (
            msg_count if isinstance(msg_count, int) and not isinstance(msg_count, bool) else 0
        )
        return groups

    def _sync_storage_groups_table(self, db, groups: list) -> None:
        """Upsert discovered Telegram storage groups into main_db.storage_groups."""
        active_idx = self.shared_state.active_group_index
        with db.locked_connection() as conn:
            cursor = conn.cursor()
            for idx, tg_id, name in groups:
                is_act = 1 if idx == active_idx else 0
                grp_msg_count = self.shared_state.current_group_msg_count if idx == active_idx else 0
                cursor.execute(
                    "SELECT group_index FROM storage_groups WHERE group_index = ? OR telegram_group_id = ?",
                    (idx, tg_id),
                )
                if cursor.fetchone():
                    if idx == active_idx:
                        cursor.execute(
                            "UPDATE storage_groups SET telegram_group_id = ?, group_name = ?, is_active = ?, msg_count = ? WHERE group_index = ?",
                            (tg_id, name, is_act, grp_msg_count, idx),
                        )
                    else:
                        cursor.execute(
                            "UPDATE storage_groups SET telegram_group_id = ?, group_name = ?, is_active = ? WHERE group_index = ?",
                            (tg_id, name, is_act, idx),
                        )
                else:
                    cursor.execute(
                        "INSERT INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) VALUES (?, ?, ?, datetime('now'), ?, ?)",
                        (idx, tg_id, name, grp_msg_count, is_act),
                    )
            conn.commit()

    async def _initialize_share_subsystem(self, client, group_ids_list: list) -> None:
        """Initialize the relay channel and restore independent share_db from storage group snapshots."""
        try:
            relay_id = await self._await_if_coro(telegram_comms.get_or_create_relay_channel(self.shared_state))
            if isinstance(relay_id, int) and not isinstance(relay_id, bool):
                self.shared_state.relay_channel_id = relay_id
                invite_pair = await self._await_if_coro(telegram_comms.get_or_export_channel_invite(client, relay_id))
                if isinstance(invite_pair, (list, tuple)) and len(invite_pair) == 2:
                    self.shared_state.relay_invite_link, self.shared_state.relay_invite_hash = invite_pair
        except Exception as relay_err:
            logger.warning(f"Relay channel setup during init encountered a non-fatal error: {relay_err}")

        from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
        from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager

        share_db = ShareDatabaseConnection()
        if not getattr(self.shared_state, "share_metadata_manager", None):
            self.shared_state.share_metadata_manager = ShareMetadataManager(share_db, self.shared_state)
        assert self.shared_state.share_metadata_manager is not None
        await self.shared_state.share_metadata_manager.initialize_db(
            client,
            group_id=group_ids_list,
            api_id=self.shared_state.api_id,
        )

    async def _initialize_forward_subsystem(self, client, group_ids_list) -> None:
        """Restore the forward_db snapshot in parallel with main/share DB startup."""
        from core_app.infrastructure.database.forward_db.forward_database import ForwardDatabaseConnection
        from core_app.infrastructure.telegram.forward_metadata_manager import ForwardMetadataManager

        forward_db = ForwardDatabaseConnection()
        if not getattr(self.shared_state, "forward_metadata_manager", None):
            self.shared_state.forward_metadata_manager = ForwardMetadataManager(forward_db, self.shared_state)
        assert self.shared_state.forward_metadata_manager is not None
        await self.shared_state.forward_metadata_manager.initialize_db(
            client,
            group_id=group_ids_list,
            api_id=self.shared_state.api_id,
        )

    async def initialize_drive(self) -> Dict[str, Any]:
        client = await utils.ensure_client_connected(self.shared_state)
        if not client or not self.shared_state.api_id:
            logger.error("Cannot initialize drive: Client or App API ID is missing.")
            return {"success": False, "error_code": ErrorCode.INITIALIZATION_FAILED}

        try:
            logger.info("Initializing TDrive...")
            async with asyncio.timeout(self._init_timeout):
                groups = await self._discover_and_mute_storage_groups(client)
                if not groups:
                    logger.error("Failed to find or create any TDrive storage group.")
                    return {"success": False, "error_code": ErrorCode.DRIVE_INITIALIZATION_FAILED}

                from core_app.infrastructure.database.main_db.database import DatabaseConnection
                from core_app.infrastructure.telegram.metadata_manager import MetadataManager

                db = DatabaseConnection()
                if not getattr(self.shared_state, "metadata_manager", None):
                    self.shared_state.metadata_manager = MetadataManager(db, self.shared_state)
                assert self.shared_state.metadata_manager is not None

                group_ids_list = list(self.shared_state.group_id_map.values())
                await asyncio.gather(
                    self.shared_state.metadata_manager.initialize_db(
                        client, group_id=group_ids_list, api_id=self.shared_state.api_id
                    ),
                    self._initialize_share_subsystem(client, group_ids_list),
                    self._initialize_forward_subsystem(client, group_ids_list),
                )
                if self._any_manager_requires_db_password():
                    logger.info("Cloud databases are password-protected and require unlocking.")
                    self.shared_state.db_encryption_password = None
                    self.shared_state.db_locked = True
                    self.shared_state.db_unlock_pending_groups = list(groups)
                    return {"success": True, "db_locked": True}

                self.shared_state.db_locked = False
                self.shared_state.db_unlock_pending_groups = []
                self._sync_storage_groups_table(db, groups)

            logger.info("TDrive initialization successful.")
            return {"success": True}
        except asyncio.TimeoutError:
            logger.error("Drive initialization timed out after 30 seconds.")
            return {"success": False, "error_code": ErrorCode.DRIVE_INITIALIZATION_TIMEOUT}
        except Exception as e:
            logger.error(f"An error occurred during drive initialization: {e}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.DRIVE_INITIALIZATION_FAILED}

    def _any_manager_requires_db_password(self) -> bool:
        """Return True when any cloud DB manager reported a snapshot needing a custom password."""
        for manager in (
            getattr(self.shared_state, "metadata_manager", None),
            getattr(self.shared_state, "share_metadata_manager", None),
            getattr(self.shared_state, "forward_metadata_manager", None),
        ):
            if manager is not None and bool(getattr(manager, "last_init_password_required", False)):
                return True
        return False

    async def unlock_cloud_db(self, password: str) -> Dict[str, Any]:
        """Unlock password-protected cloud databases by re-initializing with a custom password."""
        if not isinstance(password, str) or not password.strip():
            return {"success": False, "error_code": ErrorCode.DB_PASSWORD_REQUIRED}

        self.shared_state.db_encryption_password = password
        client = await utils.ensure_client_connected(self.shared_state)
        if not client or not self.shared_state.api_id:
            self.shared_state.db_encryption_password = None
            self.shared_state.db_locked = True
            logger.error("Cannot unlock cloud databases: client or App API ID is missing.")
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}

        managers = [
            manager
            for manager in (
                getattr(self.shared_state, "metadata_manager", None),
                getattr(self.shared_state, "share_metadata_manager", None),
                getattr(self.shared_state, "forward_metadata_manager", None),
            )
            if manager is not None
        ]
        if not managers:
            self.shared_state.db_encryption_password = None
            return {"success": False, "error_code": ErrorCode.INITIALIZATION_FAILED}

        group_ids_list = list(self.shared_state.group_id_map.values())
        try:
            results = await asyncio.gather(
                *(
                    manager.initialize_db(client, group_id=group_ids_list, api_id=self.shared_state.api_id)
                    for manager in managers
                )
            )
        except Exception as e:
            logger.error(f"Error while unlocking cloud databases: {e}", exc_info=True)
            results = []

        if self._any_manager_requires_db_password() or not results or not all(bool(r) for r in results):
            logger.warning("Cloud database unlock failed: invalid password or snapshot restore error.")
            self.shared_state.db_encryption_password = None
            self.shared_state.db_locked = True
            return {"success": False, "error_code": ErrorCode.DB_PASSWORD_INVALID}

        try:
            from core_app.infrastructure.database.main_db.database import DatabaseConnection

            db = DatabaseConnection()
            self._sync_storage_groups_table(db, self.shared_state.db_unlock_pending_groups)
        except Exception as e:
            logger.error(f"Failed to sync storage groups after unlock: {e}", exc_info=True)

        self.shared_state.db_locked = False
        self.shared_state.db_unlock_pending_groups = []
        persisted = await asyncio.to_thread(self.save_db_encryption_password, password)
        if not persisted:
            logger.warning("Cloud databases unlocked, but the password could not be persisted to info.json.")
        logger.info("Cloud databases unlocked successfully.")
        return {"success": True}

    async def get_user_info(self) -> Dict[str, Any]:
        client = await utils.ensure_client_connected(self.shared_state)
        if not client:
            logger.error("Connection failed.")
            return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}
        try:
            me = await client.get_me()
            return {
                "success": True,
                "name": f"{me.first_name} {me.last_name or ''}".strip(),
                "phone": f"+{me.phone}" if me.phone else "unknown",
                "username": me.username or "unknown",
            }
        except Exception as e:
            logger.error(f"Failed to get user info: {e}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

    async def get_user_avatar(self) -> Dict[str, Any]:
        client = await utils.ensure_client_connected(self.shared_state)
        if not client:
            logger.error("Connection failed.")
            return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

        avatar_path = "./file/user_data/user_avatar.jpg"
        try:
            path = await client.download_profile_photo("me", file=avatar_path)
            if not path:
                logger.info("User has no profile picture set.")
                return {"success": False, "error_code": ErrorCode.AVATAR_NOT_FOUND}

            loop = asyncio.get_running_loop()

            def _read_avatar():
                with open(path, "rb") as image_file:
                    return base64.b64encode(image_file.read()).decode("utf-8")

            encoded_string = await loop.run_in_executor(None, _read_avatar)
            await loop.run_in_executor(None, os.remove, path)
            return {"success": True, "avatar_base64": f"data:image/jpeg;base64,{encoded_string}"}
        except Exception as e:
            logger.error(f"Failed to get user avatar: {e}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

    @staticmethod
    def _is_sensitive_auth_file(path: str) -> bool:
        """Return True if path points to saved credentials or an encrypted session file."""
        name = os.path.basename(str(path or "")).lower()
        return name == "info.json" or name.endswith(".session.enc")

    def _cleanup_local_user_data(self, user_data_dir: str = "./file/user_data") -> tuple[bool, list[str]]:
        """Remove local user_data cache with retries and best-effort fallback for non-sensitive files."""
        from core_app.infrastructure.telegram.snapshot_cache import clear_snapshot_cache

        clear_snapshot_cache()
        if not os.path.exists(user_data_dir):
            return True, []

        retry_delays = (0.1, 0.25)
        last_err: Optional[Exception] = None
        for attempt in range(len(retry_delays) + 1):
            try:
                shutil.rmtree(user_data_dir)
                logger.info("Successfully cleaned up local file cache.")
                return True, []
            except FileNotFoundError:
                return True, []
            except OSError as exc:
                last_err = exc
                if attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])

        failed_paths: list[str] = []

        def _on_exc(_func, path: str, exc: BaseException) -> None:
            if isinstance(exc, FileNotFoundError):
                return
            failed_paths.append(path)
            logger.warning("Failed to remove local cache path %s during logout: %s", path, exc)

        try:
            shutil.rmtree(user_data_dir, onexc=_on_exc)
        except FileNotFoundError:
            return True, []
        except Exception as exc:
            logger.error("Error during local file cleanup on logout: %s", exc, exc_info=True)
            return False, failed_paths or [user_data_dir]

        sensitive_failures = [p for p in failed_paths if self._is_sensitive_auth_file(p)]
        if sensitive_failures:
            logger.error(
                "Logout cleanup failed to remove sensitive auth files %s (last retry error: %s)",
                sensitive_failures,
                last_err,
            )
            return False, failed_paths

        if failed_paths:
            logger.warning(
                "Logout cleanup completed with %d locked non-sensitive path(s) remaining: %s",
                len(failed_paths),
                failed_paths,
            )
        else:
            logger.info("Successfully cleaned up local file cache.")
        return True, failed_paths

    async def perform_logout(self) -> Dict[str, Any]:
        async with self._get_client_lock():
            await self._cancel_qr_wait_task()
            logger.info("Performing logout...")
            # Disconnect all worker bot clients in pool before clearing
            for bot_client in list(getattr(self.shared_state, "clients_pool", []) or []):
                try:
                    if bot_client and bot_client.is_connected():
                        await utils.safe_disconnect_client(bot_client)
                except Exception as bot_err:
                    logger.warning(f"Failed to disconnect worker bot during logout: {bot_err}")
            if hasattr(self.shared_state, "clients_pool") and isinstance(self.shared_state.clients_pool, list):
                self.shared_state.clients_pool.clear()

            client = self.shared_state.client
            if client and client.is_connected():
                try:
                    if self.shared_state.is_logged_in and hasattr(client, "log_out"):
                        try:
                            await asyncio.wait_for(client.log_out(), timeout=5.0)
                            logger.info("Successfully revoked Telegram session via log_out.")
                        except Exception as log_out_err:
                            logger.warning(f"Failed to revoke Telegram session via log_out: {log_out_err}")
                finally:
                    try:
                        if client.is_connected():
                            await utils.safe_disconnect_client(client)
                            logger.info("Successfully disconnected the client.")
                    except Exception as disc_err:
                        logger.warning(f"Failed to disconnect client during logout: {disc_err}")

            cleanup_ok, _failed = await asyncio.to_thread(self._cleanup_local_user_data)

            self.shared_state.client = None
            hub = getattr(self.shared_state, "client_hub", None)
            if hub is not None and callable(getattr(hub, "reset_session", None)):
                hub.reset_session()
            self.shared_state.api_id = None
            self.shared_state.api_hash = None
            self.shared_state.is_logged_in = False
            self.shared_state._group_id = None
            self.shared_state.group_id_map = {}
            self.shared_state.active_group_index = 1
            self.shared_state.current_group_msg_count = 0
            self.shared_state.relay_channel_id = None
            self.shared_state.relay_invite_link = None
            self.shared_state.relay_invite_hash = None
            self.shared_state.db_encryption_password = None
            self.shared_state.db_locked = False
            self.shared_state.db_unlock_pending_groups = []
            logger.info("In-memory session state has been cleared.")
            if not cleanup_ok:
                return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
            return {"success": True}
