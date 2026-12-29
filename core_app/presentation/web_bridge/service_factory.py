"""Composition factory assembling TDriveService runtime dependencies."""

import asyncio
from dataclasses import dataclass
import logging
from typing import Optional

from core_app.application.auth.auth_service import AuthService
from core_app.application.file_system.file_service import FileService
from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.file_system.thumbnail.manager import ThumbnailManager
from core_app.application.file_system.thumbnail.pack_publisher import ThumbnailPackPublisher
from core_app.application.health import HealthMaintenanceService
from core_app.application.ingest.ingest_service import IngestService
from core_app.application.preview.audio.player import AudioPlayerManager
from core_app.application.preview.audio.playlist_manager import PlaylistManager
from core_app.application.preview.buffer import StreamBuffer
from core_app.application.preview.video.player import VideoStreamer
from core_app.application.share.share_service import ShareService
from core_app.application.sync.sync_manager import SyncManager
from core_app.application.system.update_manager import UpdateManager
from core_app.application.system.vendor_manager import VendorComponentManager
from core_app.application.transfer.transfer_service import TransferService
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.forward_db.forward_database import ForwardDatabaseConnection
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository
from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
from core_app.infrastructure.media_metadata_adapter import DefaultMediaChunkMetadataAdapter
from core_app.infrastructure.telegram.client_hub import TelegramClientHub
from core_app.infrastructure.telegram.forward_metadata_manager import ForwardMetadataManager
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager
from core_app.presentation.native_ui.qt_polling_timer import create_qt_polling_timer

logger = logging.getLogger(__name__)


@dataclass
class ServiceDependencies:
    """Container of wired application and infrastructure dependencies for TDriveService."""

    shared_state: SharedState
    db_handler: DatabaseConnection
    file_repo: FileRepository
    folder_repo: FolderRepository
    trash_repo: TrashRepository
    metadata_manager: MetadataManager
    share_db_handler: ShareDatabaseConnection
    share_metadata_manager: ShareMetadataManager
    forward_db_handler: ForwardDatabaseConnection
    forward_metadata_manager: ForwardMetadataManager
    thumb_manager: ThumbnailManager
    preview_cache: PreviewCacheManager
    pack_publisher: ThumbnailPackPublisher
    health_service: HealthMaintenanceService
    metadata_port: DefaultMediaChunkMetadataAdapter
    buffer: StreamBuffer
    video_player: VideoStreamer
    audio_player: AudioPlayerManager
    playlist_manager: PlaylistManager
    auth_service: AuthService
    file_service: FileService
    transfer_service: TransferService
    share_service: ShareService
    vendor_manager: VendorComponentManager
    update_manager: UpdateManager
    ingest_service: IngestService


def build_service_dependencies(loop: Optional[asyncio.AbstractEventLoop] = None) -> ServiceDependencies:
    """Resolve the active event loop and construct all TDriveService collaborators in order."""
    resolved_loop = loop
    if resolved_loop:
        logger.info("TDriveService is using the provided event loop: %s", resolved_loop)
    else:
        try:
            resolved_loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("No running event loop found. Creating a new one.")
            resolved_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(resolved_loop)

    shared_state = SharedState(loop=resolved_loop)

    db_handler = DatabaseConnection(sync_manager=SyncManager())
    file_repo = FileRepository(db_handler)
    folder_repo = FolderRepository(db_handler)
    trash_repo = TrashRepository(db_handler)
    metadata_manager = MetadataManager(db_handler, shared_state)
    shared_state.metadata_manager = metadata_manager

    share_db_handler = ShareDatabaseConnection(sync_manager=SyncManager())
    share_metadata_manager = ShareMetadataManager(share_db_handler, shared_state)
    shared_state.share_metadata_manager = share_metadata_manager

    forward_db_handler = ForwardDatabaseConnection(sync_manager=SyncManager())
    forward_metadata_manager = ForwardMetadataManager(forward_db_handler, shared_state)
    shared_state.forward_metadata_manager = forward_metadata_manager

    preview_cache = PreviewCacheManager()
    thumb_manager = ThumbnailManager(preview_cache=preview_cache)
    metadata_manager.attach_preview_cache(preview_cache)
    client_hub = TelegramClientHub(
        group_id_resolver=lambda g_idx: shared_state.get_telegram_group_id(g_idx)
    )
    client_hub.bind_cooldown_store(shared_state.bot_cooldown_until)
    shared_state.client_hub = client_hub
    pack_publisher = ThumbnailPackPublisher(db_handler, preview_cache, shared_state)

    metadata_port = DefaultMediaChunkMetadataAdapter()
    buffer = StreamBuffer(shared_state, preview_cache=preview_cache, metadata_port=metadata_port)

    video_player = VideoStreamer(buffer, db_handler, metadata_port=metadata_port)
    audio_player = AudioPlayerManager(timer_factory=create_qt_polling_timer)
    playlist_manager = PlaylistManager(
        db_handler=db_handler,
        account_scope_getter=lambda: getattr(shared_state, "api_id", None),
    )

    auth_service = AuthService(shared_state)
    file_service = FileService(
        shared_state,
        thumb_manager,
        buffer=buffer,
        preview_cache=preview_cache,
        metadata_port=metadata_port,
    )
    file_service.preview_service.pack_publisher = pack_publisher
    video_player.attach_file_service(file_service)

    transfer_service = TransferService(
        shared_state,
        thumb_manager,
        metadata_manager,
        db=db_handler,
        file_repo=file_repo,
        folder_repo=folder_repo,
        trash_repo=trash_repo,
    )
    transfer_service.pack_publisher = pack_publisher  # type: ignore[attr-defined]
    share_service = ShareService(
        shared_state,
        db_handler,
        share_db_handler,
        share_metadata_manager,
        thumb_manager,
    )
    share_service.pack_publisher = pack_publisher  # type: ignore[attr-defined]
    vendor_manager = VendorComponentManager()
    update_manager = UpdateManager()
    ingest_service = IngestService(
        shared_state=shared_state,
        main_db=db_handler,
        forward_db=forward_db_handler,
        transfer_db=transfer_service.controller.transfer_db,
        transfer_service=transfer_service,
        vendor_manager=vendor_manager,
        metadata_manager=metadata_manager,
        video_streamer=video_player,
    )
    ingest_service.stream_pipeline.pack_publisher = pack_publisher  # type: ignore[attr-defined]
    ingest_service.forward_service.pack_publisher = pack_publisher  # type: ignore[attr-defined]

    from core_app.infrastructure.database.main_db.repositories.health_query_repository import HealthQueryRepository

    health_query_repo = HealthQueryRepository(db_handler, file_repo=file_repo)
    health_service = HealthMaintenanceService(
        shared_state=shared_state,
        main_db=db_handler,
        preview_cache=preview_cache,
        transfer_db=transfer_service.controller.transfer_db,
        tg_history_cache=ingest_service.tg_browser_service.history_cache,
        pack_publisher=pack_publisher,
        metadata_manager=metadata_manager,
        stream_buffer=buffer,
        video_player=video_player,
        client_hub=client_hub,
        health_query_repo=health_query_repo,
    )
    shared_state.health_service = health_service
    pack_publisher._health_notifier = health_service.notify_packs_mutated
    file_service.preview_service.health_service = health_service
    transfer_service.health_service = health_service  # type: ignore[attr-defined]

    def _on_transfer_db_corrupt(exc: BaseException):
        return health_service.request_reactive_repair(
            "transfer_db",
            "transfer_history.db",
            reason=f"runtime_corruption:{exc}",
        )

    _on_transfer_db_corrupt._tdrive_loop = resolved_loop  # type: ignore[attr-defined]
    transfer_service.controller.transfer_db.set_corruption_handler(_on_transfer_db_corrupt)

    return ServiceDependencies(
        shared_state=shared_state,
        db_handler=db_handler,
        file_repo=file_repo,
        folder_repo=folder_repo,
        trash_repo=trash_repo,
        metadata_manager=metadata_manager,
        share_db_handler=share_db_handler,
        share_metadata_manager=share_metadata_manager,
        forward_db_handler=forward_db_handler,
        forward_metadata_manager=forward_metadata_manager,
        thumb_manager=thumb_manager,
        preview_cache=preview_cache,
        pack_publisher=pack_publisher,
        health_service=health_service,
        metadata_port=metadata_port,
        buffer=buffer,
        video_player=video_player,
        audio_player=audio_player,
        playlist_manager=playlist_manager,
        auth_service=auth_service,
        file_service=file_service,
        transfer_service=transfer_service,
        share_service=share_service,
        vendor_manager=vendor_manager,
        update_manager=update_manager,
        ingest_service=ingest_service,
    )
