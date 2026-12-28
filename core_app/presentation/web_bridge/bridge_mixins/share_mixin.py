"""Encrypted share creation, preview, import, and revocation slots for Bridge."""

import asyncio
from typing import TYPE_CHECKING, Any, Optional

from PySide6.QtCore import Slot


class ShareBridgeMixin:
    """Provides pending share delivery and async share CRUD slots."""

    if TYPE_CHECKING:
        _service: Any
        _pending_share_link: Optional[str]
        _active_share_tasks: dict[str, Any]
        _cancel_task_handle: Any
        _parse_json_list: Any
        _run_background_task: Any
        queryResultReady: Any
        share_link_received: Any
        share_operation_finished: Any
        share_progress_updated: Any

    def set_pending_share_link(self, share_link: str) -> None:
        """Queue a captured share link until the web UI finishes initializing."""
        self._pending_share_link = str(share_link or "").strip() or None

    def deliver_share_link(self, share_link: str) -> None:
        """Deliver a captured share link immediately to the web UI while keeping a fallback copy."""
        clean = str(share_link or "").strip()
        if not clean:
            return
        self._pending_share_link = clean
        self.share_link_received.emit(clean)

    @Slot(result=str)
    def consume_pending_share_link(self) -> str:
        """Pop and return any pending external share link queued before Web UI readiness."""
        link = self._pending_share_link or ""
        self._pending_share_link = None
        return link

    def _track_share_task(self, request_id: str, task: Optional[asyncio.Task]) -> None:
        """Register an active share task by request_id so callers can cancel mid-flight."""
        if task is None:
            return
        self._active_share_tasks[request_id] = task
        def _on_done(_t: asyncio.Task[Any], rid: str = request_id) -> None:
            self._active_share_tasks.pop(rid, None)

        task.add_done_callback(_on_done)

    @Slot(str, str)
    def create_share_async(self, items_json: str, request_id: str):
        """Create an encrypted share package in background and emit progress/result signals."""
        items = self._parse_json_list(items_json)

        def _on_progress(progress_data: dict):
            self.share_progress_updated.emit({"request_id": request_id, **progress_data})

        coro = self._service.create_share(items, progress_callback=_on_progress)
        task = self._run_background_task(coro, self.share_operation_finished, request_id)
        self._track_share_task(request_id, task)

    @Slot(str, str)
    def preview_share_async(self, share_link: str, request_id: str):
        """Inspect and decrypt a share package header/structure in background before importing."""
        def _on_progress(progress_data: dict):
            self.share_progress_updated.emit({"request_id": request_id, **progress_data})

        coro = self._service.preview_share(share_link, progress_callback=_on_progress)
        task = self._run_background_task(coro, self.share_operation_finished, request_id)
        self._track_share_task(request_id, task)

    @Slot(str, str)
    def import_share_async(self, share_link: str, request_id: str):
        """Import a share link in background and emit progress/result signals."""
        def _on_progress(progress_data: dict):
            self.share_progress_updated.emit({"request_id": request_id, **progress_data})

        coro = self._service.import_share(share_link, progress_callback=_on_progress)
        task = self._run_background_task(coro, self.share_operation_finished, request_id)
        self._track_share_task(request_id, task)

    @Slot(str, result=bool)
    def cancel_share_operation(self, request_id: str) -> bool:
        """Cancel an active share create, preview, or import operation by request_id."""
        task = self._active_share_tasks.get(request_id)
        if task is not None and not task.done():
            self._cancel_task_handle(task)
            return True
        return False

    @Slot(str)
    def get_shares_async(self, request_id: str):
        """List all created shares asynchronously via queryResultReady."""
        self._run_background_task(self._service.get_shares(), self.queryResultReady, request_id)

    @Slot(int, str)
    def delete_share_async(self, share_id: int, request_id: str):
        """Delete a share package and orphan relay chunks asynchronously."""
        self._run_background_task(self._service.delete_share(share_id), self.share_operation_finished, request_id)
