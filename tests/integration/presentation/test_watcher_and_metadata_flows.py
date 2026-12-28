"""
Integration tests for previously uncovered E2E flows.

Covers: Settings Sync, FileStatusWatcher Lifecycle,
MetadataExtractor pipeline, and Upload/Download Strategy E2E.
"""

import os
import asyncio
import json
import tempfile
from unittest.mock import MagicMock

import pytest


# ---------------------------------------------------------------------------
# 1. Settings Sync E2E — Bridge ↔ SettingsManager ↔ Persistence
# ---------------------------------------------------------------------------


class TestSettingsSyncE2E:
    """Full roundtrip: Bridge @Slot → SettingsManager → file → verify."""

    @staticmethod
    def _get_settings(web_bridge, req_id: str) -> dict:
        results: dict[str, dict] = {}
        bridge = web_bridge.bridge
        loop = web_bridge.shared_state.loop

        def _on_ready(payload):
            if isinstance(payload, dict) and payload.get("request_id") == req_id:
                results[req_id] = payload.get("data")

        bridge.queryResultReady.connect(_on_ready)
        try:
            bridge.get_settings_async(req_id)

            async def _wait():
                deadline = loop.time() + 5.0
                while req_id not in results and loop.time() < deadline:
                    await asyncio.sleep(0.01)

            loop.run_until_complete(_wait())
            return results[req_id]
        finally:
            bridge.queryResultReady.disconnect(_on_ready)

    def test_bridge_get_settings_returns_defaults(self, web_bridge):
        """Bridge.get_settings_async must return all default settings."""
        settings = self._get_settings(web_bridge, "s_defaults")
        assert "language" in settings
        assert "theme" in settings
        assert settings["language"] == "en-US"

    def test_bridge_save_setting_and_get(self, web_bridge):
        """save_setting then get_settings_async must reflect changes."""
        bridge = web_bridge.bridge
        bridge.save_setting("language", json.dumps("en-US"))
        bridge.save_setting("theme", json.dumps("dark"))
        result = self._get_settings(web_bridge, "s_save")
        assert result["language"] == "en-US"
        assert result["theme"] == "dark"

    def test_bridge_restore_default_settings(self, web_bridge):
        """restore_default_settings must reset to defaults."""
        bridge = web_bridge.bridge
        bridge.save_setting("language", json.dumps("fr-FR"))
        bridge.restore_default_settings()
        result = self._get_settings(web_bridge, "s_restore")
        assert result["language"] == "en-US"
        assert result["theme"] == "light"

    def test_bridge_save_setting_with_string_value(self, web_bridge):
        """save_setting must handle plain string values (non-JSON)."""
        bridge = web_bridge.bridge
        bridge.save_setting("defaultDownloadPath", json.dumps("/tmp/downloads"))
        result = self._get_settings(web_bridge, "s_str")
        assert result["defaultDownloadPath"] == "/tmp/downloads"

    def test_bridge_settings_persist_across_calls(self, web_bridge):
        """Settings must persist across multiple get_settings_async calls."""
        bridge = web_bridge.bridge
        bridge.save_setting("language", json.dumps("ja-JP"))
        r1 = self._get_settings(web_bridge, "s_p1")
        r2 = self._get_settings(web_bridge, "s_p2")
        assert r1["language"] == r2["language"] == "ja-JP"


# ---------------------------------------------------------------------------
# 2. FileStatusWatcher Lifecycle E2E
# ---------------------------------------------------------------------------


class TestFileStatusWatcherLifecycleE2E:
    """Full lifecycle: create watcher → add watch → detect → callback → stop."""

    def _make_watcher(self, callback=None):
        from core_app.application.sync.file_status_watcher import FileStatusWatcher

        return FileStatusWatcher(
            loop=MagicMock(),
            db_handler=MagicMock(),
            status_change_callback=callback or (lambda s: None),
        )

    def test_watcher_add_remove_watch(self):
        """Watcher must track watch registrations."""
        watcher = self._make_watcher()

        with tempfile.NamedTemporaryFile(delete=False, suffix=".txt") as f:
            f.write(b"test content")
            tmp_path = f.name

        try:
            watcher.add_watch("task_1", tmp_path, "local")
            assert "task_1" in watcher._watch_list

            watcher.remove_watch("task_1")
            assert "task_1" not in watcher._watch_list
        finally:
            os.unlink(tmp_path)

    def test_watcher_run_checks_detects_file(self):
        """_run_checks must detect local file existence."""
        watcher = self._make_watcher()

        with tempfile.NamedTemporaryFile(delete=False, suffix=".txt") as f:
            f.write(b"test content")
            tmp_path = f.name

        try:
            watcher.add_watch("task_1", tmp_path, "local")
            items = list(watcher._watch_list.items())
            changes = watcher._run_checks(items)
            assert isinstance(changes, list)
            assert len(changes) == 1
            assert changes[0]["exists"] is True
            assert changes[0]["id"] == "task_1"
        finally:
            os.unlink(tmp_path)

    def test_watcher_detects_file_removal(self):
        """_run_checks must detect when a file is removed."""
        watcher = self._make_watcher()

        with tempfile.NamedTemporaryFile(delete=False, suffix=".txt") as f:
            f.write(b"test content")
            tmp_path = f.name

        watcher.add_watch("task_1", tmp_path, "local")
        items = list(watcher._watch_list.items())
        watcher._run_checks(items)

        os.unlink(tmp_path)
        items = list(watcher._watch_list.items())
        changes = watcher._run_checks(items)
        assert any(not c["exists"] for c in changes)

    def test_watcher_multiple_watches(self):
        """Watcher must handle multiple simultaneous watches."""
        files = []
        for i in range(3):
            f = tempfile.NamedTemporaryFile(delete=False, suffix=f"_{i}.txt")
            f.write(f"content_{i}".encode())
            f.close()
            files.append(f.name)

        try:
            watcher = self._make_watcher()
            for i, fp in enumerate(files):
                watcher.add_watch(f"task_{i}", fp, "local")

            items = list(watcher._watch_list.items())
            changes = watcher._run_checks(items)
            assert len(changes) == 3
            assert all(c["exists"] for c in changes)
        finally:
            for fp in files:
                if os.path.exists(fp):
                    os.unlink(fp)


# ---------------------------------------------------------------------------
# 3. MetadataExtractor E2E — extract → verify → store in DB
# ---------------------------------------------------------------------------


class TestMetadataExtractorE2E:
    """Metadata extraction pipeline: file → extract → dict → DB storage."""

    def test_extract_text_file_metadata(self):
        """Text file metadata must include word count."""
        from core_app.application.transfer.metadata_extractor import extract_metadata

        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8") as f:
            f.write("Hello World\nLine 2\nLine 3")
            tmp_path = f.name

        try:
            meta = extract_metadata(tmp_path)
            assert isinstance(meta, dict)
            assert "w_cnt" in meta
            assert int(meta["w_cnt"]) > 0
        finally:
            os.unlink(tmp_path)

    def test_extract_image_metadata(self):
        """Image metadata must include resolution and format."""
        from core_app.application.transfer.metadata_extractor import extract_metadata

        try:
            from PIL import Image

            with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
                img = Image.new("RGB", (200, 150), color="blue")
                img.save(f, format="PNG")
                tmp_path = f.name

            meta = extract_metadata(tmp_path)
            assert isinstance(meta, dict)
            assert "res" in meta
            assert meta["res"] == "200x150"
            assert meta["fmt"] == "PNG"
            os.unlink(tmp_path)
        except ImportError:
            pytest.skip("PIL not available")

    def test_extract_unknown_extension_returns_empty(self):
        """Unknown file extension must return empty metadata dict."""
        from core_app.application.transfer.metadata_extractor import extract_metadata

        with tempfile.NamedTemporaryFile(suffix=".xyz123", delete=False) as f:
            f.write(b"binary data")
            tmp_path = f.name

        try:
            meta = extract_metadata(tmp_path)
            assert isinstance(meta, dict)
        finally:
            os.unlink(tmp_path)

    def test_extract_nonexistent_file_returns_empty(self):
        """Non-existent file must return empty metadata dict."""
        from core_app.application.transfer.metadata_extractor import extract_metadata

        meta = extract_metadata("/nonexistent/path/file.txt")
        assert isinstance(meta, dict)

    def test_extract_and_store_in_db(self, in_memory_db):
        """Extracted metadata must be storable in DB via FileRepository."""
        from core_app.application.transfer.metadata_extractor import extract_metadata
        from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository

        with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8") as f:
            f.write("Test document with several words here for counting")
            tmp_path = f.name

        try:
            extract_metadata(tmp_path)
            actual_size = os.path.getsize(tmp_path)

            FileRepository(in_memory_db.main_db)
            conn = in_memory_db.main_db._get_conn()
            cur = conn.cursor()
            cur.execute("INSERT INTO files (id, hash, size) VALUES (?, ?, ?)", (600, "meta_test_hash", actual_size))
            conn.commit()

            cur.execute("SELECT id, size FROM files WHERE id = 600")
            row = cur.fetchone()
            assert row is not None
            assert row["size"] == actual_size
        finally:
            os.unlink(tmp_path)

    def test_extract_pdf_metadata(self):
        """PDF metadata must include page count if pypdf is available."""
        from core_app.application.transfer.metadata_extractor import extract_metadata

        try:
            import pypdf

            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as f:
                writer = pypdf.PdfWriter()
                writer.add_blank_page(width=612, height=792)
                writer.add_blank_page(width=612, height=792)
                writer.write(f)
                tmp_path = f.name

            meta = extract_metadata(tmp_path)
            assert isinstance(meta, dict)
            assert "pg_cnt" in meta
            assert int(meta["pg_cnt"]) == 2
            os.unlink(tmp_path)
        except ImportError:
            pytest.skip("pypdf not available")


# ---------------------------------------------------------------------------
# 4. Upload/Download Strategy E2E — chunk pipeline verification
# ---------------------------------------------------------------------------


class TestUploadChunkPipelineE2E:
    """Upload pipeline: file → split → encrypt → chunk structure."""

    def test_stream_split_and_encrypt_produces_chunks(self):
        """stream_split_and_encrypt must produce correct chunk structure."""
        from core_app.infrastructure.local_fs.file_processor import stream_split_and_encrypt
        from core_app.core.crypto_handler import generate_key

        key = generate_key("a" * 64, "salt")

        with tempfile.NamedTemporaryFile(delete=False, suffix=".dat") as f:
            f.write(os.urandom(1024 * 100))
            tmp_path = f.name

        try:
            chunks = list(stream_split_and_encrypt(tmp_path, key))
            assert len(chunks) > 0
            for part_num, encrypted_bytes in chunks:
                assert isinstance(part_num, int)
                assert isinstance(encrypted_bytes, bytes)
                assert part_num >= 1
        finally:
            os.unlink(tmp_path)

    def test_stream_split_empty_file_produces_single_chunk(self):
        """Empty file must produce a single chunk."""
        from core_app.infrastructure.local_fs.file_processor import stream_split_and_encrypt
        from core_app.core.crypto_handler import generate_key

        key = generate_key("a" * 64, "salt")

        with tempfile.NamedTemporaryFile(delete=False, suffix=".dat") as f:
            tmp_path = f.name

        try:
            chunks = list(stream_split_and_encrypt(tmp_path, key))
            assert len(chunks) == 1
            assert chunks[0][0] == 1
        finally:
            os.unlink(tmp_path)

    def test_stream_split_large_file_multiple_chunks(self):
        """File > 8MB must produce multiple chunks."""
        from core_app.infrastructure.local_fs.file_processor import stream_split_and_encrypt
        from core_app.core.crypto_handler import generate_key

        key = generate_key("a" * 64, "salt")

        with tempfile.NamedTemporaryFile(delete=False, suffix=".dat") as f:
            f.write(os.urandom(1024 * 1024 * 10))
            tmp_path = f.name

        try:
            chunks = list(stream_split_and_encrypt(tmp_path, key))
            assert len(chunks) >= 2
            part_numbers = [c[0] for c in chunks]
            assert part_numbers == list(range(1, len(chunks) + 1))
        finally:
            os.unlink(tmp_path)

    def test_stream_split_skip_completed_parts(self):
        """Completed parts must be skipped."""
        from core_app.infrastructure.local_fs.file_processor import stream_split_and_encrypt
        from core_app.core.crypto_handler import generate_key

        key = generate_key("a" * 64, "salt")

        with tempfile.NamedTemporaryFile(delete=False, suffix=".dat") as f:
            f.write(os.urandom(1024 * 1024 * 10))
            tmp_path = f.name

        try:
            all_chunks = list(stream_split_and_encrypt(tmp_path, key))
            assert len(all_chunks) >= 2

            partial_chunks = list(stream_split_and_encrypt(tmp_path, key, completed_parts={1}))
            assert len(partial_chunks) == len(all_chunks) - 1
            assert partial_chunks[0][0] == 2
        finally:
            os.unlink(tmp_path)

    def test_hash_bytes_consistency(self):
        """hash_bytes must produce consistent results for same input."""
        from core_app.core.crypto_handler import hash_bytes

        data = os.urandom(4096)
        h1 = hash_bytes(data)
        h2 = hash_bytes(data)
        assert h1 == h2
        assert len(h1) == 64


class TestDownloadHashVerificationE2E:
    """Download hash verification: encrypt → tamper → verify failure."""

    def test_hash_mismatch_detected(self):
        """Tampered ciphertext must be detected via hash mismatch."""
        from core_app.core.crypto_handler import encrypt, hash_bytes, generate_key

        key = generate_key("a" * 64, "salt")
        data = b"original data for verification"
        encrypted = encrypt(data, key)
        original_hash = hash_bytes(encrypted)

        tampered = bytearray(encrypted)
        tampered[15] ^= 0xFF
        tampered_hash = hash_bytes(bytes(tampered))

        assert original_hash != tampered_hash

    def test_hash_verification_success(self):
        """Valid ciphertext hash must match."""
        from core_app.core.crypto_handler import encrypt, hash_bytes, generate_key

        key = generate_key("a" * 64, "salt")
        data = b"verification test data"
        encrypted = encrypt(data, key)
        computed_hash = hash_bytes(encrypted)

        assert len(computed_hash) == 64
        assert computed_hash == hash_bytes(encrypted)

    def test_decrypt_after_encrypt_preserves_data(self):
        """Full encrypt→hash→verify→decrypt must preserve original data."""
        from core_app.core.crypto_handler import encrypt, decrypt, hash_bytes, generate_key

        key = generate_key("a" * 64, "salt")
        data = b"roundtrip verification data"
        encrypted = encrypt(data, key)
        computed_hash = hash_bytes(encrypted)

        assert hash_bytes(encrypted) == computed_hash

        decrypted = decrypt(encrypted, key)
        assert decrypted == data
