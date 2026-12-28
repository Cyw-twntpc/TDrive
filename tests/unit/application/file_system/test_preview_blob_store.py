"""Unit contract tests for PreviewBlobStore hashing, atomic writes, and category mapping."""

from __future__ import annotations

import os
import threading
from unittest.mock import MagicMock

import pytest

from core_app.application.file_system.preview_blob_store import (
    PreviewBlobStore,
    category_for_content_type,
    derive_key,
    hash_digest,
)


@pytest.mark.unit
class TestPreviewBlobStore:
    """Verify PreviewBlobStore utility functions and atomic file persistence contracts."""

    def test_category_for_content_type_mappings_and_fallback(self):
        assert category_for_content_type("video_chunk") == "video_chunk"
        assert category_for_content_type("audio_chunk") == "audio_chunk"
        assert category_for_content_type("document_preview") == "document"
        assert category_for_content_type("image_preview") == "image"
        assert category_for_content_type("text") == "text"
        assert category_for_content_type("unknown_type") == "document"

    def test_hash_digest_and_derive_key_are_deterministic_and_one_way(self):
        source_hash = "a" * 64
        digest1 = hash_digest(source_hash)
        digest2 = hash_digest(source_hash)
        assert digest1 == digest2
        assert len(digest1) == 64
        assert digest1 != source_hash

        key1 = derive_key(source_hash)
        key2 = derive_key(source_hash)
        assert key1 == key2
        assert len(key1) == 32

    def test_write_blob_atomic_persists_and_cleans_temp_on_failure(self, tmp_path, monkeypatch):
        store = PreviewBlobStore(
            manager=MagicMock(),
            lock=threading.RLock(),
            ensure_conn=MagicMock(),
            is_closed=lambda: False,
            blob_dir=str(tmp_path),
            resolve_total_cap=lambda: 1024 * 1024,
            category_quotas={"document": 512 * 1024},
            min_free_disk_bytes=0,
            clock=lambda: 100.0,
            wall_clock=lambda: 1_700_000_000.0,
        )

        target = store.abs_blob_path("sub/blob.enc")
        store.write_blob_atomic(target, b"encrypted-bytes")
        assert os.path.exists(target)
        with open(target, "rb") as f:
            assert f.read() == b"encrypted-bytes"

        # Simulate os.replace failure and verify temp file is unlinked cleanly
        failing_target = store.abs_blob_path("sub/failing.enc")
        tmp_file = f"{failing_target}.custom.tmp"

        def _fail_replace(_src, _dst):
            raise OSError("simulated replace failure")

        monkeypatch.setattr(os, "replace", _fail_replace)
        with pytest.raises(OSError, match="simulated replace failure"):
            store.write_blob_atomic(failing_target, b"partial", tmp_path=tmp_file)
        assert not os.path.exists(tmp_file)
        assert not os.path.exists(failing_target)
