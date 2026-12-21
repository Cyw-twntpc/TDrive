"""
Tests for FileService.search_db_items async bridge.

Covers: payload format (batch/done/error), exception paths, empty results.
Source: core_app/application/file_system/file_service.py:360-389
"""

import pytest
from unittest.mock import MagicMock, patch

from core_app.application.file_system.file_service import FileService
from core_app.core import errors


# ─── Helpers ──────────────────────────────────────────────────────────────────


def _make_file_service():
    """Build a FileService with mocked dependencies."""
    ss = MagicMock()
    service = FileService.__new__(FileService)
    service.shared_state = ss
    service.thumb_manager = MagicMock()
    return service


async def _noop():
    return None


# ─── Tests ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_search_emits_done():
    """Normal search: done payload is emitted after thread completes."""
    service = _make_file_service()
    emitter = MagicMock()

    async def fake_to_thread(fn):
        fn()
        return None

    with patch("core_app.application.file_system.file_service.asyncio.to_thread", side_effect=fake_to_thread):
        await service.search_db_items(0, "test", emitter, "req-1")

    calls = [c[0][0] for c in emitter.call_args_list]
    assert calls[-1] == {"request_id": "req-1", "type": "done"}


@pytest.mark.asyncio
async def test_search_to_thread_failure_emits_error():
    """When asyncio.to_thread itself fails, ASYNC_CALL_FAILED error is emitted."""
    service = _make_file_service()
    emitter = MagicMock()

    async def fail_to_thread(fn):
        raise RuntimeError("thread pool dead")

    with patch("core_app.application.file_system.file_service.asyncio.to_thread", side_effect=fail_to_thread):
        await service.search_db_items(0, "test", emitter, "req-2")

    calls = [c[0][0] for c in emitter.call_args_list]
    assert len(calls) == 1
    assert calls[0]["type"] == "error"
    assert calls[0]["data"]["error_code"] == errors.ErrorCode.ASYNC_CALL_FAILED
    assert calls[0]["request_id"] == "req-2"


@pytest.mark.asyncio
async def test_search_empty_term_emits_done():
    """Empty search term still completes with done payload."""
    service = _make_file_service()
    emitter = MagicMock()

    async def fake_to_thread(fn):
        fn()
        return None

    with patch("core_app.application.file_system.file_service.asyncio.to_thread", side_effect=fake_to_thread):
        await service.search_db_items(0, "", emitter, "req-3")

    calls = [c[0][0] for c in emitter.call_args_list]
    assert calls[-1]["type"] == "done"
    assert calls[-1]["request_id"] == "req-3"


@pytest.mark.asyncio
async def test_search_thread_local_db_error_emits_internal_error():
    """If db_search_sync raises internally, error payload is emitted."""
    service = _make_file_service()
    emitter = MagicMock()

    # Patch DatabaseConnection inside the file_service module to raise
    async def fake_to_thread(fn):
        fn()
        return None

    with (
        patch("core_app.application.file_system.file_service.DatabaseConnection", side_effect=Exception("DB boom")),
        patch("core_app.application.file_system.file_service.asyncio.to_thread", side_effect=fake_to_thread),
    ):
        await service.search_db_items(0, "test", emitter, "req-6")

    calls = [c[0][0] for c in emitter.call_args_list]
    error_calls = [p for p in calls if p["type"] == "error"]
    assert len(error_calls) == 1
    assert error_calls[0]["data"]["error_code"] == errors.ErrorCode.INTERNAL_ERROR
