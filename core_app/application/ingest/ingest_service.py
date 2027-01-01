"""Unified ingest orchestrator routing Strategy 1-4 tasks, duplicate checks, and startup sweeps."""

import asyncio
import logging
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Protocol, Set, Union, cast

from core_app.application.ingest.contracts import IngestProgressEvent

from core_app.application.ingest.forward_ingest_service import ForwardIngestService
from core_app.application.ingest.mse_capture import mux_mse_session
from core_app.application.ingest.mse_mux_runner import MseMuxRunnerMixin
from core_app.application.ingest.sniff_worker import SniffWorker
from core_app.application.ingest.stream_ingest import StreamIngestPipeline
from core_app.application.ingest.task_registry import IngestTaskRegistryMixin
from core_app.application.ingest.telegram_browser_service import TelegramBrowserService
from core_app.application.ingest.tg_ingest_runner import TelegramIngestRunnerMixin
from core_app.application.ingest.url_router import IngestUrlRouter
from core_app.application.ingest.web_ingest_runner import WebIngestRunnerMixin
from core_app.application.ingest.ytdlp_ingest import YtDlpIngestPipeline
from core_app.application.ingest.ytdlp_manager import YtDlpManager
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    class _UploadProgressCallback(Protocol):
        """Callable upload progress adapter carrying terminal error_code state."""

        error_code: Optional[str]

        def __call__(self, _tid: str, *args: Any, **kwargs: Any) -> None: ...


class _IngestPipelineError(RuntimeError):
    """Carries structured ErrorCode plus captured subprocess log tail on ingest failure."""

    def __init__(self, error_code: str, detail: str = "", log_tail: str = ""):
        super().__init__(error_code)
        self.error_code = error_code
        self.detail = detail
        self.log_tail = log_tail


class IngestService(
    IngestTaskRegistryMixin,
    WebIngestRunnerMixin,
    MseMuxRunnerMixin,
    TelegramIngestRunnerMixin,
):
    """Facade coordinating URL routing, duplicate detection, and Strategy 1-4 ingest execution."""

    def __init__(
        self,
        shared_state,
        main_db,
        forward_db,
        transfer_db,
        transfer_service,
        vendor_manager,
        metadata_manager,
        video_streamer=None,
        settings_manager: Optional[SettingsManager] = None,
        pack_publisher: Optional[Any] = None,
    ):
        self.shared_state = shared_state
        self.main_db = main_db
        self.forward_db = forward_db
        self.transfer_db = transfer_db
        self.transfer_service = transfer_service
        self.vendor_manager = vendor_manager
        self.metadata_manager = metadata_manager
        self.settings_manager = settings_manager if settings_manager is not None else SettingsManager()

        self.url_router = IngestUrlRouter()
        self.ytdlp_manager = YtDlpManager()
        self.ytdlp_pipeline = YtDlpIngestPipeline(
            ytdlp_manager=self.ytdlp_manager,
            vendor_manager=self.vendor_manager,
            settings_manager=self.settings_manager,
        )
        upload_strategy = (
            (getattr(transfer_service, "uploader", None) or getattr(transfer_service, "upload_strategy", None))
            if transfer_service
            else None
        )
        self.stream_pipeline = StreamIngestPipeline(
            shared_state=self.shared_state,
            main_db=self.main_db,
            transfer_db=self.transfer_db,
            upload_strategy=upload_strategy,
            metadata_manager=self.metadata_manager,
            pack_publisher=pack_publisher,
        )
        self.forward_service = ForwardIngestService(
            shared_state=self.shared_state,
            main_db=self.main_db,
            forward_db=self.forward_db,
            thumb_manager=getattr(transfer_service, "thumb_manager", None) if transfer_service else None,
            metadata_manager=self.metadata_manager,
            pack_publisher=pack_publisher,
        )
        self.tg_browser_service = TelegramBrowserService(
            shared_state=self.shared_state,
            main_db=self.main_db,
            forward_db=self.forward_db,
            video_streamer=video_streamer,
        )
        self.sniff_worker = SniffWorker(
            proxy_getter=lambda: str(self.settings_manager.get("ingestProxy", "") or "").strip()
        )
        self.queue_repo = QueueRepository(self.transfer_db)
        self.file_repo = FileRepository(self.main_db)
        self._progress_callback: Optional[Callable[[Dict[str, Any]], None]] = None
        self._refresh_callback: Optional[Callable[[List[int]], None]] = None
        self._request_context_provider: Optional[Callable[[str], tuple]] = None
        self._active_ingest_tasks: Dict[str, asyncio.Task] = {}
        self._paused_task_ids: Set[str] = set()
        self._stage_update_tasks: Set[asyncio.Task] = set()
        self._tools_ensure_lock = asyncio.Lock()

    def set_progress_callback(self, callback: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        """Register callback receiving live web_ingest / tg_forward transfer progress updates."""
        self._progress_callback = callback

    def set_refresh_callback(self, callback: Optional[Callable[[List[int]], None]]) -> None:
        """Register callback invoked when ingested files should refresh target folders in UI."""
        self._refresh_callback = callback

    def set_request_context_provider(self, provider: Optional[Callable[[str], tuple]]) -> None:
        """Register a thread-safe provider returning live (cookies, headers) for retry/resume."""
        self._request_context_provider = provider

    def _emit_progress(self, payload: Union[Dict[str, Any], IngestProgressEvent]) -> None:
        cb = self._progress_callback
        if cb is None:
            return
        try:
            cb(cast(Dict[str, Any], payload))
        except Exception as exc:
            logger.debug("Ingest progress callback failed: %s", exc)

    def _emit_refresh(self, folder_id: Optional[int]) -> None:
        if folder_id is None or self._refresh_callback is None:
            return
        try:
            self._refresh_callback([int(folder_id)])
        except Exception as exc:
            logger.debug("Ingest refresh callback failed: %s", exc)

    def _make_upload_progress_adapter(
        self,
        *,
        task_id: str,
        strategy: str,
        domain: str,
        file_name: str,
        total_bytes: int = 0,
        save_mode: str = "cloud",
        base_pct: int = 60,
        span_pct: int = 40,
    ) -> "_UploadProgressCallback":
        """Adapt UploadStrategy's progress contract into ingest progress events."""
        uploaded = 0

        def _cb(_tid: str, *args: Any, **kwargs: Any) -> None:
            nonlocal uploaded
            if len(args) == 2:
                uploaded += max(0, int(args[0]))
                speed = args[1]
            elif len(args) >= 4:
                if args[3] == "failed":
                    typed_cb.error_code = kwargs.get("error_code") or ErrorCode.TASK_FAILED
                return
            else:
                return
            pct = min(100, int(uploaded * 100 / total_bytes)) if total_bytes > 0 else 0
            self._emit_progress(
                self._build_ingest_progress(
                    task_id=task_id,
                    strategy=strategy,
                    save_mode=save_mode,
                    stage="uploading",
                    stage_progress=pct,
                    domain=domain,
                    file_name=file_name,
                    status="transferring",
                    progress=min(99, base_pct + int(pct * span_pct / 100)),
                    speed=speed,
                )
            )

        typed_cb: Any = _cb
        typed_cb.error_code = None
        return typed_cb

    def _make_stream_progress_adapter(
        self,
        *,
        task_id: str,
        domain: str,
        file_name: str,
        estimated_bytes: int = 0,
    ) -> Callable[..., None]:
        """Adapt StreamIngestPipeline's ``(task_id, current, total, stage)`` progress callback."""

        def _cb(_tid: str, current: int, total: int, stage: str = "encrypting") -> None:
            pct = min(100, int(current * 100 / total)) if total else 0
            normalized_stage = "uploading" if stage == "encrypting" else stage
            self._emit_progress(
                self._build_ingest_progress(
                    task_id=task_id,
                    strategy="memory_stream",
                    stage=normalized_stage,
                    stage_progress=pct,
                    domain=domain,
                    file_name=file_name,
                    status="transferring",
                    progress=pct,
                    uploaded_bytes=int(current),
                    total_bytes=int(total or estimated_bytes or 0),
                )
            )

        return _cb


__all__ = [
    "IngestService",
    "_IngestPipelineError",
    "mux_mse_session",
]
