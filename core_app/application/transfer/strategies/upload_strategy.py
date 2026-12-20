"""Thin facade composing upload strategy mixins while preserving all patchable imports."""

import logging

from core_app.application.transfer.metadata_extractor import extract_metadata
from core_app.application.transfer.strategies.base_strategy import TransferStrategy
from core_app.application.transfer.strategies.upload import (
    UploadDedupMixin,
    UploadFileBatchMixin,
    UploadFolderMixin,
    UploadPreviewsMixin,
    _to_extended_path,
)
from core_app.core import crypto_handler, utils
from core_app.infrastructure.local_fs import file_processor as fp
from core_app.infrastructure.telegram import telegram_comms

logger = logging.getLogger(__name__)


class UploadStrategy(
    UploadFileBatchMixin,
    UploadFolderMixin,
    UploadPreviewsMixin,
    UploadDedupMixin,
    TransferStrategy,
):
    """Coordinates single-file, batch, and recursive folder uploads with deduplication and previews."""

    async def start(self, task_type: str, *args, **kwargs):
        if task_type == 'files':
            return await self.upload_files(*args, **kwargs)
        if task_type == 'folder':
            return await self.upload_folder_recursive(*args, **kwargs)
        return None


__all__ = [
    "UploadStrategy",
    "_to_extended_path",
    "crypto_handler",
    "extract_metadata",
    "fp",
    "telegram_comms",
    "utils",
]
