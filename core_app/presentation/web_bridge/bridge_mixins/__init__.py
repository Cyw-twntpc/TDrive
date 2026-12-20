"""Domain mixin classes composing QWebChannel @Slot methods for Bridge without altering public API."""

from core_app.presentation.web_bridge.bridge_mixins.auth_mixin import AuthBridgeMixin
from core_app.presentation.web_bridge.bridge_mixins.files_mixin import FilesBridgeMixin
from core_app.presentation.web_bridge.bridge_mixins.ingest_mixin import IngestBridgeMixin
from core_app.presentation.web_bridge.bridge_mixins.share_mixin import ShareBridgeMixin
from core_app.presentation.web_bridge.bridge_mixins.system_mixin import SystemBridgeMixin
from core_app.presentation.web_bridge.bridge_mixins.transfer_mixin import TransferBridgeMixin

__all__ = [
    "AuthBridgeMixin",
    "FilesBridgeMixin",
    "IngestBridgeMixin",
    "ShareBridgeMixin",
    "SystemBridgeMixin",
    "TransferBridgeMixin",
]
