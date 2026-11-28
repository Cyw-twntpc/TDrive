import logging
import os
import json
import asyncio
import base64
import qrcode
import io
import shutil
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError, PhoneCodeInvalidError, ApiIdInvalidError, PasswordHashInvalidError, PhoneNumberInvalidError
from telethon.sessions import StringSession
from core_app.core.errors import ErrorCode

from typing import TYPE_CHECKING, Dict, Any, Optional, Callable
if TYPE_CHECKING:
    from core_app.core.shared_state import SharedState

from core_app.core import utils
from core_app.core import crypto_handler
from core_app.infrastructure.telegram import telegram_comms
from core_app.application.auth.session_manager import SessionManager


logger = logging.getLogger(__name__)

class AuthService:
    def __init__(self, shared_state: 'SharedState'):
        self.shared_state = shared_state

    # --- Credential Management ---

    def _get_saved_api_credentials(self) -> Optional[tuple[int, str]]:
        try:
            info_path = './file/user_data/info.json'
            if not os.path.exists(info_path):
                logger.info("Local credentials file 'info.json' not found.")
                return None, None
            
            with open(info_path, 'r') as f:
                info = json.load(f)
            
            api_id = info.get("api_id")
            encrypted_blob = info.get("secure_data_blob")
            if not (api_id and encrypted_blob):
                logger.warning("Credentials file 'info.json' is incomplete.")
                return None, None

            decrypted_data = crypto_handler.decrypt_secure_data(encrypted_blob, str(api_id))
            if decrypted_data:
                logger.info("Successfully loaded and decrypted API credentials from local storage.")
                return int(api_id), decrypted_data.get("api_hash")
            else:
                logger.warning("Failed to decrypt local API credentials.")
                return None, None
        except Exception as e:
            logger.error(f"An unexpected error occurred while reading credentials: {e}", exc_info=True)
            return None, None

    def _save_api_credentials(self):
        try:
            os.makedirs('./file/user_data', exist_ok=True)
            
            api_id_str = str(self.shared_state.api_id)
            secure_data = {"api_hash": self.shared_state.api_hash}
            
            if os.path.exists('./file/user_data/info.json'):
                try:
                    with open('./file/user_data/info.json', 'r') as f:
                        current_info = json.load(f)
                    decrypted_blob = crypto_handler.decrypt_secure_data(current_info.get("secure_data_blob"), api_id_str)
                    if decrypted_blob and 'group_id' in decrypted_blob:
                        secure_data['group_id'] = decrypted_blob['group_id']
                except (json.JSONDecodeError, TypeError):
                    logger.warning("Could not read existing info.json, it will be overwritten.")

            encrypted_blob = crypto_handler.encrypt_secure_data(secure_data, api_id_str)
            final_info = { "api_id": self.shared_state.api_id, "secure_data_blob": encrypted_blob }

            with open('./file/user_data/info.json', 'w') as f:
                json.dump(final_info, f)
            logger.info("API credentials have been successfully encrypted and saved.")
            
            # Trigger session save on credential update
            if self.shared_state.client and self.shared_state.client.session:
                SessionManager.save_session(self.shared_state.client.session, self.shared_state.api_id)
                
        except Exception as e:
            logger.error(f"Failed to save credentials: {e}", exc_info=True)

    # --- Core Authentication Logic ---
    
    async def check_startup_login(self) -> Dict[str, Any]:
        api_id, api_hash = self._get_saved_api_credentials()
        if not (api_id and api_hash):
            logger.info("No saved API credentials found. Login required.")
            return {"logged_in": False}
            
        session = SessionManager.load_session(api_id)
        client = TelegramClient(session, api_id, api_hash)
        
        try:
            await client.connect()
            if await client.is_user_authorized():
                logger.info("Valid session detected. Proceeding with startup initialization.")
                self.shared_state.client = client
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
                        await active_client.disconnect()
                    if client and client.is_connected():
                        await client.disconnect()
                    self.shared_state.client = None
                    self.shared_state.is_logged_in = False
                    return {"logged_in": False, "expired_session": True, "api_id": api_id, "api_hash": api_hash}
            else:
                logger.info("Session is invalid or expired. Re-login required.")
                await client.disconnect()
                return {"logged_in": False, "expired_session": True, "api_id": api_id, "api_hash": api_hash}
        except Exception as e:
            logger.error(f"Error during startup check: {e}", exc_info=True)
            active_client = self.shared_state.client
            if active_client and active_client is not client and active_client.is_connected():
                await active_client.disconnect()
            if client and client.is_connected():
                await client.disconnect()
            self.shared_state.client = None
            self.shared_state.is_logged_in = False
            if api_id and api_hash:
                return {"logged_in": False, "expired_session": True, "api_id": api_id, "api_hash": api_hash}
            return {"logged_in": False}

    async def verify_api_credentials(self, api_id: int, api_hash: str) -> Dict[str, Any]:
        client = None
        try:
            # Disconnect any previously attached client before creating a new session
            if self.shared_state.client:
                try:
                    if self.shared_state.client.is_connected():
                        await self.shared_state.client.disconnect()
                except Exception as disc_err:
                    logger.warning(f"Failed to disconnect previous client during credential verification: {disc_err}")
                finally:
                    self.shared_state.client = None

            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, lambda: os.makedirs('./file/user_data', exist_ok=True))
            
            # Start with a fresh session for new login attempt
            session = StringSession() 

            client = TelegramClient(session, api_id, api_hash)
            await client.connect()
            
            self.shared_state.client = client
            self.shared_state.api_id = api_id
            self.shared_state.api_hash = api_hash
            
            return {"success": True, "authorized": False}
        except ApiIdInvalidError:
            logger.warning(f"API credential verification failed for api_id: {api_id}")
            if client and client.is_connected(): await client.disconnect()
            return {"success": False, "error_code": ErrorCode.INVALID_API_CREDENTIALS}
        except Exception as e:
            logger.error(f"Connection failed during API credential verification: {e}", exc_info=True)
            if client and client.is_connected(): await client.disconnect()
            return {"success": False, "error_code": ErrorCode.CONNECTION_FAILED}

    async def start_qr_login(self, event_callback: Callable) -> Dict[str, Any]:
        client = self.shared_state.client
        if not client or not client.is_connected():
            logger.warning("QR login requested, but client is not connected.")
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}
            
        try:
            qr_login = await client.qr_login()
            
            qr = qrcode.QRCode(version=1, box_size=10, border=5)
            qr.add_data(qr_login.url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            
            buffer = io.BytesIO()
            img.save(buffer, format='PNG')
            img_str = base64.b64encode(buffer.getvalue()).decode()

            self.shared_state.create_background_task(self._wait_for_qr_login(qr_login, event_callback))

            return {"success": True, "qr_url": f"data:image/png;base64,{img_str}"}
        except ApiIdInvalidError:
            logger.warning(f"QR code generation failed due to invalid API credentials.")
            return {"success": False, "error_code": ErrorCode.INVALID_API_CREDENTIALS}
        except Exception as e:
            logger.error(f"QR code generation failed: {e}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.QR_GENERATION_FAILED}

    async def _wait_for_qr_login(self, qr_login, event_callback: Callable):
        try:
            await qr_login.wait()
            self.shared_state.is_logged_in = True
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self._save_api_credentials)
            event_callback({"status": "completed"})
        except SessionPasswordNeededError:
            event_callback({"status": "password_needed"})
        except Exception as e:
            logger.warning(f"Error during QR login wait: {e}")
            event_callback({"status": "failed", "error_code": ErrorCode.INTERNAL_ERROR})

    async def send_code_request(self, phone_number: str) -> Dict[str, Any]:
        client = self.shared_state.client
        if not client:
            logger.error("Client is not initialized.")
            return {"success": False, "error_code": ErrorCode.CLIENT_NOT_CONNECTED}
        try:
            sent_code = await client.send_code_request(phone_number)
            self.shared_state.phone = phone_number
            self.shared_state.phone_code_hash = sent_code.phone_code_hash
            return {"success": True}
        except PhoneNumberInvalidError:
            logger.warning(f"Invalid phone number provided: {phone_number}")
            return {"success": False, "error_code": ErrorCode.PHONE_NUMBER_INVALID}
        except Exception as e:
            logger.error(f"Failed to send code to {phone_number}: {e}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.SEND_CODE_FAILED}

    async def submit_verification_code(self, code: str) -> Dict[str, Any]:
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
        except PhoneCodeInvalidError:
            logger.warning("An invalid verification code was submitted.")
            return {"success": False, "error_code": ErrorCode.INVALID_VERIFICATION_CODE}
        except SessionPasswordNeededError:
            return {"success": True, "password_needed": True}
        except Exception as e:
            logger.error(f"Unknown error while submitting verification code: {e}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

    async def submit_password(self, password: str) -> Dict[str, Any]:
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
        except Exception as e:
            logger.error(f"Unknown error while submitting password: {e}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

    async def reset_client_for_new_login_method(self) -> Dict[str, bool]:
        try:
            if self.shared_state.client and self.shared_state.client.is_connected():
                await self.shared_state.client.disconnect()
            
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
            logger.info("Client has been reset for a new login method.")
            return {"success": True}
        except Exception as e:
            logger.error(f"An error occurred while resetting the client: {e}", exc_info=True)
            return {"success": False}

    async def initialize_drive(self) -> Dict[str, Any]:
        client = await utils.ensure_client_connected(self.shared_state)
        if not client or not self.shared_state.api_id:
            msg = "Cannot initialize drive: Client or App API ID is missing."
            logger.error(msg)
            return {"success": False, "error_code": ErrorCode.INITIALIZATION_FAILED}

        try:
            logger.info("Initializing TDrive...")
            async with asyncio.timeout(45):
                async def _await_if_coro(val):
                    if asyncio.iscoroutine(val) or hasattr(val, '__await__'):
                        return await val
                    return val

                # 1. Scan all TDrive storage groups via get_all_tdrive_groups
                groups_res = telegram_comms.get_all_tdrive_groups(self.shared_state)
                groups = await _await_if_coro(groups_res)

                if not isinstance(groups, list) or not groups:
                    # Fallback to find or create primary group
                    primary_res = telegram_comms.get_group_id(self.shared_state)
                    primary_id = await _await_if_coro(primary_res)
                    if primary_id and isinstance(primary_id, int):
                        groups = [(1, primary_id, "TDrive")]
                    else:
                        groups = []

                if not isinstance(groups, list) or not groups:
                    logger.error("Failed to find or create any TDrive storage group.")
                    return {"success": False, "error_code": ErrorCode.DRIVE_INITIALIZATION_FAILED}

                # 2. Call _ensure_permanently_muted on every storage group
                for idx, tg_id, name in groups:
                    mute_res = telegram_comms._ensure_permanently_muted(self.shared_state, tg_id)
                    await _await_if_coro(mute_res)

                # 3. Determine active storage group and build shared_state mappings
                highest_group = max(groups, key=lambda x: x[0])
                active_idx = highest_group[0]
                active_tg_id = highest_group[1]

                self.shared_state.group_id_map = {idx: tg_id for idx, tg_id, _ in groups}
                self.shared_state.active_group_index = active_idx
                self.shared_state.group_id = active_tg_id

                # 4. Query real message count of active group for accurate rotation threshold tracking
                msg_count_res = telegram_comms.get_group_message_count(client, active_tg_id)
                msg_count = await _await_if_coro(msg_count_res)
                if isinstance(msg_count, int) and not isinstance(msg_count, bool):
                    self.shared_state.current_group_msg_count = msg_count
                else:
                    self.shared_state.current_group_msg_count = 0

                # 5. Restore DB snapshot across all storage groups BEFORE upserting live storage_groups
                from core_app.infrastructure.database.main_db.database import DatabaseConnection
                from core_app.infrastructure.telegram.metadata_manager import MetadataManager
                db = DatabaseConnection()
                if not getattr(self.shared_state, 'metadata_manager', None):
                    self.shared_state.metadata_manager = MetadataManager(db, self.shared_state)

                group_ids_list = list(self.shared_state.group_id_map.values())
                await self.shared_state.metadata_manager.initialize_db(
                    client,
                    group_id=group_ids_list,
                    api_id=self.shared_state.api_id
                )

                # 6. Populate/upsert SQLite storage_groups table with live discovered groups
                with db.locked_connection() as conn:
                    cursor = conn.cursor()
                    for idx, tg_id, name in groups:
                        is_act = 1 if idx == active_idx else 0
                        grp_msg_count = self.shared_state.current_group_msg_count if idx == active_idx else 0
                        cursor.execute("SELECT group_index FROM storage_groups WHERE group_index = ? OR telegram_group_id = ?", (idx, tg_id))
                        row = cursor.fetchone()
                        if row:
                            if idx == active_idx:
                                cursor.execute(
                                    "UPDATE storage_groups SET telegram_group_id = ?, group_name = ?, is_active = ?, msg_count = ? WHERE group_index = ?",
                                    (tg_id, name, is_act, grp_msg_count, idx)
                                )
                            else:
                                cursor.execute(
                                    "UPDATE storage_groups SET telegram_group_id = ?, group_name = ?, is_active = ? WHERE group_index = ?",
                                    (tg_id, name, is_act, idx)
                                )
                        else:
                            cursor.execute(
                                "INSERT INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) VALUES (?, ?, ?, datetime('now'), ?, ?)",
                                (idx, tg_id, name, grp_msg_count, is_act)
                            )
                    conn.commit()

                # 7. Auto-create or locate TDrive_Share relay channel and export permanent invite
                try:
                    relay_res = telegram_comms.get_or_create_relay_channel(self.shared_state)
                    relay_id = await _await_if_coro(relay_res)
                    if isinstance(relay_id, int) and not isinstance(relay_id, bool):
                        self.shared_state.relay_channel_id = relay_id
                        invite_res = telegram_comms.get_or_export_channel_invite(client, relay_id)
                        invite_pair = await _await_if_coro(invite_res)
                        if isinstance(invite_pair, (list, tuple)) and len(invite_pair) == 2:
                            self.shared_state.relay_invite_link, self.shared_state.relay_invite_hash = invite_pair
                except Exception as relay_err:
                    logger.warning(f"Relay channel setup during init encountered a non-fatal error: {relay_err}")

                # 8. Restore independent Share DB snapshot across storage groups
                from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
                from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager
                share_db = ShareDatabaseConnection()
                if not getattr(self.shared_state, 'share_metadata_manager', None):
                    self.shared_state.share_metadata_manager = ShareMetadataManager(share_db, self.shared_state)
                await self.shared_state.share_metadata_manager.initialize_db(
                    client,
                    group_id=group_ids_list,
                    api_id=self.shared_state.api_id,
                )

            logger.info("TDrive initialization successful.")
            return {"success": True}
        except asyncio.TimeoutError:
            logger.error("Drive initialization timed out after 30 seconds.")
            return {"success": False, "error_code": ErrorCode.DRIVE_INITIALIZATION_TIMEOUT}
        except Exception as e:
            logger.error(f"An error occurred during drive initialization: {e}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.DRIVE_INITIALIZATION_FAILED}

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
        
        avatar_path = './file/user_data/user_avatar.jpg'
        try:
            path = await client.download_profile_photo('me', file=avatar_path)
            if not path: 
                logger.info("User has no profile picture set.")
                return {"success": False, "error_code": ErrorCode.AVATAR_NOT_FOUND}
            
            loop = asyncio.get_running_loop()

            def _read_avatar():
                with open(path, "rb") as image_file:
                    return base64.b64encode(image_file.read()).decode('utf-8')

            encoded_string = await loop.run_in_executor(None, _read_avatar)
            await loop.run_in_executor(None, os.remove, path)
            return {"success": True, "avatar_base64": f"data:image/jpeg;base64,{encoded_string}"}
        except Exception as e:
            logger.error(f"Failed to get user avatar: {e}", exc_info=True)
            return {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}

    async def perform_logout(self) -> Dict[str, Any]:
        logger.info("Performing logout...")
        # Disconnect all worker bot clients in pool before clearing
        for bot_client in list(getattr(self.shared_state, 'clients_pool', []) or []):
            try:
                if bot_client and bot_client.is_connected():
                    await bot_client.disconnect()
            except Exception as bot_err:
                logger.warning(f"Failed to disconnect worker bot during logout: {bot_err}")
        if hasattr(self.shared_state, 'clients_pool') and isinstance(self.shared_state.clients_pool, list):
            self.shared_state.clients_pool.clear()

        client = self.shared_state.client
        if client and client.is_connected():
            await client.disconnect()
            logger.info("Successfully disconnected the client.")
        
        try:
            if os.path.exists('./file/user_data'):
                shutil.rmtree('./file/user_data')
                logger.info("Successfully cleaned up local file cache.")
        except Exception as e:
            logger.error(f"Error during local file cleanup on logout: {e}", exc_info=True)
        self.shared_state.client = None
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
        logger.info("In-memory session state has been cleared.")
        return {"success": True}