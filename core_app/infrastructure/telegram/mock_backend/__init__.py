"""Persistent simulated Telegram backend for TDrive Test Mode."""

from core_app.infrastructure.telegram.mock_backend.client import MockTelegramClient
from core_app.infrastructure.telegram.mock_backend.seeder import (
    DEMO_CHANNEL_ID,
    DEMO_FORUM_ID,
    PROTECTED_CHANNEL_ID,
    ensure_drive_samples,
    ensure_telegram_browser_samples,
)
from core_app.infrastructure.telegram.mock_backend.store import (
    DEFAULT_RELAY_INVITE_HASH,
    DEFAULT_RELAY_INVITE_LINK,
    MAIN_STORAGE_GROUP_ID,
    RELAY_CHANNEL_ID,
    MockTelegramStore,
)

__all__ = [
    "DEFAULT_RELAY_INVITE_HASH",
    "DEFAULT_RELAY_INVITE_LINK",
    "DEMO_CHANNEL_ID",
    "DEMO_FORUM_ID",
    "MAIN_STORAGE_GROUP_ID",
    "PROTECTED_CHANNEL_ID",
    "RELAY_CHANNEL_ID",
    "MockTelegramClient",
    "MockTelegramStore",
    "ensure_drive_samples",
    "ensure_telegram_browser_samples",
]
