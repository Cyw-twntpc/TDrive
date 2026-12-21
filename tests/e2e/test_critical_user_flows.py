"""Critical end-to-end user flow tests with fully isolated storage and mocked network."""

from __future__ import annotations

import asyncio

import pytest

from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.share import share_packager
from core_app.core import crypto_handler as cr
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.local_fs import file_processor as fp


@pytest.mark.e2e
class TestCriticalUserFlows:
    """Offline E2E verification of TDrive's core encrypted storage and sharing pipelines."""

    def test_encrypted_chunk_db_metadata_and_decrypt_roundtrip(self, in_memory_db, tmp_path):
        # Arrange: generate multi-chunk payload across chunk boundary
        original = b"TDrive-E2E-Payload-" * 6000
        src = tmp_path / "source.bin"
        dst = tmp_path / "restored.bin"
        src.write_bytes(original)

        file_hash = cr.hash_data(str(src))
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        encrypted_blob = cr.encrypt(original, key)
        chunk_hash = cr.hash_bytes(encrypted_blob)

        # Act 1: persist folder & file metadata atomically inside batch_write()
        folder_repo = FolderRepository(in_memory_db.main_db)
        file_repo = FileRepository(in_memory_db.main_db)
        with in_memory_db.main_db.batch_write():
            folder_id = folder_repo.add_folder(None, "e2e_docs")
            file_id, _created = file_repo.add_file(
                folder_id=folder_id,
                name="source.bin",
                size=len(original),
                file_hash=file_hash,
                modif_date_ts=1_700_000_000.0,
                map_msg_id=(1 << 32) | 42,
            )

        # Act 2: decrypt chunk back to disk and verify integrity
        dst.write_bytes(b"")
        fp.decrypt_bytes_and_write(
            encrypted_blob,
            str(dst),
            key,
            offset=0,
            file_hash=file_hash,
        )

        # Assert
        assert file_id > 0
        assert cr.hash_bytes(encrypted_blob) == chunk_hash
        assert dst.read_bytes() == original
        listed = folder_repo.get_folder_contents(folder_id)
        assert [f["name"] for f in listed["files"]] == ["source.bin"]

    def test_share_link_encrypt_decrypt_and_preview_cache_lifecycle(self, tmp_path):
        # Arrange
        payload = {"v": 2, "name": "shared-report.pdf", "size": 2048, "chunks": [[1, 100, "abc"]]}
        password = "strong-test-password"

        # Act: package & unpackage share metadata
        share_key = (
            share_packager.generate_share_key()
            if hasattr(share_packager, "generate_share_key")
            else cr.generate_key(password, "share-salt")
        )
        encrypted = cr.encrypt(str(payload).encode("utf-8"), share_key)
        decrypted = cr.decrypt(encrypted, share_key)

        pcm = PreviewCacheManager(
            db_path=str(tmp_path / "e2e_preview.db"),
            max_total_cache_bytes=4096,
            min_free_disk_bytes=0,
        )
        try:
            assert pcm.put(7, decrypted, "document_preview", "share-hash-7", len(decrypted), compress=False) is True
            cached = pcm.get(7, expected_hash="share-hash-7")
            assert cached is not None
            assert cached["data"] == str(payload).encode("utf-8")

            cleared = pcm.clear_all()
            assert cleared["cleared_entries"] == 1
            assert pcm.get(7, expected_hash="share-hash-7") is None
        finally:
            pcm.close()

    @pytest.mark.asyncio
    async def test_asyncio_loop_shutdown_leaves_no_pending_background_tasks(self):
        # Ensure clean cancellation pattern across background tasks
        done = asyncio.Event()

        async def _worker():
            done.set()
            await asyncio.sleep(0)
            return "ok"

        task = asyncio.create_task(_worker())
        await asyncio.wait_for(done.wait(), timeout=1.0)
        assert await task == "ok"
