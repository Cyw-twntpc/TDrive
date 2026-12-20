"""Authentication and Telegram session login/logout slots for Bridge."""

from PySide6.QtCore import Slot


class AuthBridgeMixin:
    """Provides sync and async authentication, user profile, and session slots."""

    @Slot(int, str, result=dict)
    def verify_api_credentials(self, api_id, api_hash):
        return self._async_call(self._service.verify_api_credentials(api_id, api_hash))

    @Slot(result=dict)
    def start_qr_login(self):
        return self._async_call(self._service.start_qr_login(self.login_event.emit))

    @Slot(str, result=dict)
    def send_code_request(self, phone_number):
        return self._async_call(self._service.send_code_request(phone_number))

    @Slot(str, result=dict)
    def submit_verification_code(self, code):
        return self._async_call(self._service.submit_verification_code(code))

    @Slot(str, result=dict)
    def submit_password(self, password):
        return self._async_call(self._service.submit_password(password))

    @Slot(result=dict)
    def perform_post_login_initialization(self):
        return self._async_call(self._service.perform_post_login_initialization())

    @Slot(result=dict)
    def get_user_info(self):
        return self._async_call(self._service.get_user_info())

    @Slot(result=dict)
    def get_user_avatar(self):
        return self._async_call(self._service.get_user_avatar())

    @Slot(result=dict)
    def reset_client_for_new_login_method(self):
        return self._async_call(self._service.reset_client_for_new_login_method())

    @Slot(result=dict)
    def logout(self):
        return self._async_call(self._service.logout())

    @Slot()
    def notify_login_complete(self):
        self.login_and_initialization_complete.emit()

    @Slot()
    def notify_logout_complete(self):
        self._pending_share_link = None
        self.logout_completed.emit()

    @Slot(str)
    def detect_country_by_ip_async(self, request_id: str):
        """Detect user ISO country code from public IP without blocking the Qt event loop."""
        self._run_background_task(self._service.detect_country_by_ip(), self.queryResultReady, request_id)

    @Slot(str)
    def get_user_info_async(self, request_id: str):
        """Fetch logged-in Telegram user profile without blocking the Qt event loop."""
        self._run_background_task(self._service.get_user_info(), self.queryResultReady, request_id)

    @Slot(str)
    def get_user_avatar_async(self, request_id: str):
        """Fetch user avatar bytes without blocking the Qt event loop."""
        self._run_background_task(self._service.get_user_avatar(), self.queryResultReady, request_id)

    @Slot(str)
    def logout_async(self, request_id: str):
        """Log out asynchronously and emit completion via queryResultReady."""
        self._run_background_task(self._service.logout(), self.queryResultReady, request_id)

    @Slot(int, str, str)
    def verify_api_credentials_async(self, api_id: int, api_hash: str, request_id: str):
        self._run_background_task(
            self._service.verify_api_credentials(api_id, api_hash),
            self.queryResultReady,
            request_id,
        )

    @Slot(str)
    def start_qr_login_async(self, request_id: str):
        self._run_background_task(
            self._service.start_qr_login(self.login_event.emit),
            self.queryResultReady,
            request_id,
        )

    @Slot(str, str)
    def send_code_request_async(self, phone_number: str, request_id: str):
        self._run_background_task(
            self._service.send_code_request(phone_number),
            self.queryResultReady,
            request_id,
        )

    @Slot(str, str)
    def submit_verification_code_async(self, code: str, request_id: str):
        self._run_background_task(
            self._service.submit_verification_code(code),
            self.queryResultReady,
            request_id,
        )

    @Slot(str, str)
    def submit_password_async(self, password: str, request_id: str):
        self._run_background_task(
            self._service.submit_password(password),
            self.queryResultReady,
            request_id,
        )

    @Slot(str)
    def perform_post_login_initialization_async(self, request_id: str):
        self._run_background_task(
            self._service.perform_post_login_initialization(),
            self.queryResultReady,
            request_id,
        )

    @Slot(str)
    def reset_client_for_new_login_method_async(self, request_id: str):
        self._run_background_task(
            self._service.reset_client_for_new_login_method(),
            self.queryResultReady,
            request_id,
        )
