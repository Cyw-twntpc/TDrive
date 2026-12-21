"""TypedDict structural contracts shared across ingest services, pipelines, queue records, and UI panels."""

from typing import Any, Dict, List, Optional, TypedDict


class IngestTaskFileDetails(TypedDict, total=False):
    """Schema stored inside QueueRepository sub-task `file_details` JSON for ingest jobs."""

    source_url: str
    normalized_url: str
    source_domain: str
    title: str
    ingest_strategy: str
    save_mode: str
    track_mode: str
    remote_url: str
    content_length: int
    etag: str
    last_modified: str
    mime_type: str
    uploaded_parts: list
    bytes_uploaded: int
    ingest_options: Dict[str, Any]
    tg_ingest_options: Dict[str, Any]
    last_log: str
    time_frame: List[float]
    split_chapters: bool


class IngestProgressEvent(TypedDict, total=False):
    """Standardized progress/terminal event emitted by IngestService for UI and TransferService updates."""

    task_id: str
    type: str
    task_type: str
    ingest_strategy: str
    save_mode: str
    track_mode: str
    local_path: Optional[str]
    stage: str
    stage_progress: int
    source_domain: str
    file_name: str
    status: str
    progress: int
    uploaded_bytes: int
    downloaded_bytes: int
    total_bytes: int
    speed: float
    eta: float
    sleep_seconds: float
    error_code: str
    error_detail: str
    last_log: str
    log_available: bool


class FormatOptionSpec(TypedDict, total=False):
    """Structured option dictionary stored on DownloadPanelWidget format items and submitted to IngestService."""

    label: str
    format_id: str
    vcodec: str
    acodec: str
    track_mode: str
    estimated_bytes: int
