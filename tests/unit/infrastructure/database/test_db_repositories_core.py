"""
Exhaustive unit tests for TDrive infrastructure modules:
- database/main_db/ (database.py, transaction_logger.py, file_repository.py, folder_repository.py, trash_repository.py)
- database/transfer_db/ (transfer_database.py, queue_repository.py)
- local_fs/file_processor.py
- telegram/ (bot_manager.py, metadata_manager.py, telegram_comms.py)
"""

import os
import time
import asyncio
import pytest
from unittest.mock import MagicMock, AsyncMock, patch

from core_app.infrastructure.database.main_db.transaction_logger import TransactionLogger
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository

from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository

from core_app.infrastructure.local_fs.file_processor import (
    stream_split_and_encrypt,
    decrypt_bytes_and_write,
    get_unique_filepath,
    prepare_download_file,
    write_chunk_to_file,
)

from core_app.infrastructure.telegram.bot_manager import BotManager
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.infrastructure.telegram import telegram_comms
from core_app.core import utils
from core_app.core.shared_state import SharedState
from core_app.core import crypto_handler as cr


class TestMainDatabase:
    def test_database_connection_initialization_and_schema(self, in_memory_db):
        main_db = in_memory_db.main_db
        assert main_db is not None
        assert main_db.run_integrity_check() is True

        conn = main_db._get_conn()
        cursor = conn.cursor()

        # Verify seed data (TDrive and Recycle Bin)
        cursor.execute("SELECT id, name FROM folders WHERE parent_id IS NULL")
        roots = {row["name"]: row["id"] for row in cursor.fetchall()}
        assert "TDrive" in roots
        assert "Recycle Bin" in roots

    def test_rebuild_search_index(self, in_memory_db):
        main_db = in_memory_db.main_db
        main_db.rebuild_search_index()
        assert main_db.run_integrity_check() is True

    def test_run_integrity_check_failure_returns_false(self, in_memory_db):
        main_db = in_memory_db.main_db
        mock_conn = MagicMock()
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [("corrupted database line 1",)]
        mock_conn.cursor.return_value = mock_cursor
        with patch.object(main_db, "_get_conn", return_value=mock_conn):
            assert main_db.run_integrity_check() is False

    def test_run_integrity_check_exception_returns_false(self, in_memory_db):
        main_db = in_memory_db.main_db
        with patch.object(main_db, "_get_conn", side_effect=RuntimeError("DB access error")):
            assert main_db.run_integrity_check() is False

    def test_get_conn_file_database(self, tmp_path, in_memory_db):
        main_db = in_memory_db.main_db
        file_db_path = str(tmp_path / "custom_test.db")
        conn = main_db._get_conn(db_path=file_db_path)
        assert conn is not None
        conn.close()

    def test_transaction_logger_operations(self, tmp_path):
        log_path = str(tmp_path / "transaction.log")
        logger_inst = TransactionLogger(log_path=log_path)

        # Test appending entries
        logger_inst.append("INSERT INTO test VALUES (?)", (1,))
        logger_inst.append("UPDATE test SET val = ?", (2,))
        assert os.path.exists(log_path)

        # Test rotation
        logger_inst.rotate()
        bak_path = log_path + ".bak"
        assert os.path.exists(bak_path)
        # Primary log is truncated/cleared on rotate
        assert os.path.getsize(log_path) == 0

        # Test clear
        logger_inst.clear()
        assert not os.path.exists(bak_path)

    def test_file_and_folder_repositories(self, in_memory_db):
        main_db = in_memory_db.main_db
        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)

        # Get folder tree
        tree = folder_repo.get_folder_tree()
        assert len(tree) >= 1
        root_id = tree[0]["id"]

        new_folder_id = folder_repo.add_folder(root_id, "TestFolder")
        assert new_folder_id is not None
        folder_contents = folder_repo.get_folder_contents(root_id)
        assert any(f["id"] == new_folder_id for f in folder_contents["folders"])

        # Create file mapping
        file_hash = "abc123def456hash"
        file_id, ui_id = file_repo.add_file(
            folder_id=new_folder_id,
            name="test_file.txt",
            modif_date_ts=time.time(),
            file_hash=file_hash,
            size=1024,
            map_msg_id=100,
        )
        assert file_id is not None

        retrieved_file = file_repo.get_file_details(ui_id)
        assert retrieved_file is not None
        assert retrieved_file["hash"] == file_hash

        # Update file map_msg_id
        file_repo.update_file_map_msg_id(file_id, 200)
        updated_file = file_repo.get_file_details(ui_id)
        assert updated_file["map_msg_id"] == 200

    def test_trash_repository_operations(self, in_memory_db):
        main_db = in_memory_db.main_db
        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)
        trash_repo = TrashRepository(main_db)

        tree = folder_repo.get_folder_tree()
        root_id = tree[0]["id"]

        file_id, ui_id = file_repo.add_file(
            folder_id=root_id, name="trash_file.txt", modif_date_ts=time.time(), file_hash="hash_for_trash", size=500
        )

        # Move to trash (soft delete)
        trash_repo.soft_delete_item(ui_id, "file")

        trashed = trash_repo.get_trashed_items()
        assert len(trashed["files"]) >= 1
        assert any(item["id"] == ui_id for item in trashed["files"])

        # Restore from trash
        restored_name = trash_repo.restore_item(ui_id, "file")
        assert restored_name == "trash_file.txt"
        assert len(trash_repo.get_trashed_items()["files"]) == 0


class TestTransferDatabase:
    def test_queue_repository_lifecycle(self, in_memory_db):
        transfer_db = in_memory_db.transfer_db
        repo = QueueRepository(transfer_db)

        # Add main task
        task_id = "task_001"
        repo.create_main_task(
            {
                "task_id": task_id,
                "type": "upload",
                "local_path": "/tmp/test.dat",
                "total_size": 2048,
                "is_folder": False,
                "status": "queued",
                "created_at": time.time(),
                "updated_at": time.time(),
            }
        )

        all_tasks = repo.get_all_tasks()
        assert task_id in all_tasks["uploads"]
        assert all_tasks["uploads"][task_id]["status"] == "queued"

        # Update main task status
        repo.update_main_task_status(task_id, "transferring", time.time())
        status = repo.get_main_task_status(task_id)
        assert status == "transferring"

        # Add sub task
        sub_task_id = "sub_001"
        repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": sub_task_id,
                    "main_task_id": task_id,
                    "local_path": "/tmp/test.dat",
                    "total_size": 2048,
                    "status": "queued",
                }
            ]
        )

        # Update sub task status
        repo.update_sub_task_status(sub_task_id, "completed")

        # Delete task
        repo.delete_task(task_id)
        assert repo.get_task(task_id) is None


class TestLocalFSFileProcessor:
    def test_get_unique_filepath(self, tmp_path):
        existing_file = tmp_path / "document.pdf"
        existing_file.write_text("dummy")

        path1 = get_unique_filepath(str(tmp_path), "document.pdf")
        assert path1 == str(tmp_path / "document (1).pdf")

        path2 = get_unique_filepath(str(tmp_path), "new_file.txt")
        assert path2 == str(tmp_path / "new_file.txt")

    def test_prepare_download_file(self, tmp_path):
        file_path = str(tmp_path / "download.bin")
        expected_size = 1024 * 10

        prepare_download_file(file_path, expected_size)
        assert os.path.exists(file_path)
        assert os.path.getsize(file_path) == expected_size

        # Test resume matching size
        prepare_download_file(file_path, expected_size)
        assert os.path.getsize(file_path) == expected_size

        # Test size mismatch reset
        prepare_download_file(file_path, 2048)
        assert os.path.getsize(file_path) == 2048

    def test_write_chunk_to_file_and_decrypt_write(self, tmp_path):
        file_path = str(tmp_path / "target.bin")
        prepare_download_file(file_path, 100)

        data = b"HELLO_WORLD_CHUNK"
        write_chunk_to_file(file_path, 0, data)

        with open(file_path, "rb") as f:
            content = f.read(len(data))
            assert content == data

        # Test decrypt_bytes_and_write
        key = cr.generate_key("password", "salt")
        plaintext = b"ENCRYPTED_CHUNK_DATA"
        encrypted = cr.encrypt(plaintext, key)

        decrypt_bytes_and_write(encrypted, file_path, key, offset=20)
        with open(file_path, "rb") as f:
            f.seek(20)
            read_bytes = f.read(len(plaintext))
            assert read_bytes == plaintext

    def test_stream_split_and_encrypt(self, tmp_path):
        sample_file = tmp_path / "sample_large.dat"
        payload = b"X" * (1024 * 1024 * 2)  # 2MB
        sample_file.write_bytes(payload)

        key = cr.generate_key("my_pass", "my_salt")
        chunks = list(stream_split_and_encrypt(str(sample_file), key))
        assert len(chunks) >= 1

        # Verify chunk 1 decrypted matches content
        part_num, enc_bytes = chunks[0]
        assert part_num == 1
        decrypted = cr.decrypt(enc_bytes, key)
        assert len(decrypted) > 0

    def test_stream_split_empty_file(self, tmp_path):
        empty_file = tmp_path / "empty.dat"
        empty_file.write_bytes(b"")

        key = cr.generate_key("my_pass", "my_salt")
        chunks = list(stream_split_and_encrypt(str(empty_file), key))
        assert len(chunks) == 1
        part_num, enc_bytes = chunks[0]
        assert part_num == 1
        decrypted = cr.decrypt(enc_bytes, key)
        assert decrypted == b""


class TestTelegramBotManager:
    def test_bot_manager_crud(self, in_memory_db):
        bm = BotManager(db=in_memory_db.main_db)

        # Add bot
        assert bm.add_bot(1234, "1234:ABCtoken_string_here_1234567890", "worker_bot_1") is True
        bots = bm.get_all_bots()
        assert len(bots) == 1
        assert bots[0]["username"] == "worker_bot_1"

        # Mark joined
        assert bm.mark_bot_joined(1234) is True
        bots = bm.get_all_bots()
        assert bots[0]["group_joined"] == 1

        # Remove bot
        assert bm.remove_bot(1234) is True
        assert len(bm.get_all_bots()) == 0

    @pytest.mark.asyncio
    async def test_bot_manager_init_saved_bots(self, in_memory_db, mock_telethon_client):
        bm = BotManager(db=in_memory_db.main_db)
        bm.add_bot(1001, "1001:token_abc", "bot_1001")
        bm.mark_bot_joined(1001)

        state = SharedState()
        state.api_id = 12345
        state.api_hash = "hash123"
        state.clients_pool = []

        mock_bot_client = AsyncMock()
        mock_bot_client.is_connected = MagicMock(return_value=True)
        mock_bot_client.start = AsyncMock()
        mock_bot_client.is_user_authorized = AsyncMock(return_value=True)

        with patch("core_app.infrastructure.telegram.bot_manager.TelegramClient", return_value=mock_bot_client):
            await bm.init_saved_bots(state)
            assert len(state.clients_pool) == 1
            mock_bot_client.start.assert_called_once_with(bot_token="1001:token_abc")


class TestTelegramMetadataManager:
    @pytest.mark.asyncio
    async def test_metadata_manager_save_and_fetch_map_file(self, in_memory_db, mock_telethon_client):
        state = SharedState()
        state.client = mock_telethon_client
        state.group_id = -100123
        state.group_id_map = {1: -100123}
        state.is_logged_in = True
        state.loop = asyncio.get_running_loop()

        mm = MetadataManager(db_handler=in_memory_db.main_db, shared_state=state)

        map_data = {"1": {"c": [[1, utils.encode_global_msg_id(1, 555), "part_hash_1"]], "m": {"filename": "test.txt"}}}

        mock_msg = MagicMock()
        mock_msg.id = 777
        mock_telethon_client.send_message = AsyncMock(return_value=mock_msg)
        mock_telethon_client.get_messages = AsyncMock(return_value=[mock_msg])

        expected_packed_id = utils.encode_global_msg_id(1, 777)
        msg_id = await mm.save_map_file(mock_telethon_client, group_id=-100123, api_id=12345, map_data=map_data)
        assert msg_id == expected_packed_id

        # Fetch map file (from cache or mock)
        fetched_data = await mm.fetch_map_file(mock_telethon_client, api_id=12345, map_msg_id=expected_packed_id)
        assert fetched_data == map_data

    @pytest.mark.asyncio
    async def test_sync_db_to_cloud(self, in_memory_db, mock_telethon_client):
        state = SharedState()
        state.client = mock_telethon_client
        state.is_logged_in = True
        state.loop = asyncio.get_running_loop()

        mm = MetadataManager(db_handler=in_memory_db.main_db, shared_state=state)

        mock_snapshot_msg = MagicMock()
        mock_snapshot_msg.id = 8888
        mock_telethon_client.send_file = AsyncMock(return_value=mock_snapshot_msg)
        mock_telethon_client.get_messages = AsyncMock(return_value=[])

        await mm.sync_db_to_cloud(mock_telethon_client, group_id=-100123, api_id=12345)
        mock_telethon_client.send_file.assert_called_once()


class TestTelegramComms:
    @pytest.mark.asyncio
    async def test_retry_with_backoff_success(self):
        call_count = 0

        async def dummy_func():
            nonlocal call_count
            call_count += 1
            if call_count < 2:
                raise OSError("Temporary failure")
            return "SUCCESS"

        res = await telegram_comms._retry_with_backoff(dummy_func, max_retries=3, base_delay=0.01)
        assert res == "SUCCESS"
        assert call_count == 2

    @pytest.mark.asyncio
    async def test_get_group_id_existing(self, mock_telethon_client):
        mock_group = MagicMock()
        mock_group.is_group = True
        mock_group.name = "TDrive"
        mock_group.id = 998877
        mock_telethon_client.get_dialogs = AsyncMock(return_value=[mock_group])
        mock_telethon_client.get_entity = AsyncMock(return_value=mock_group)

        shared_state = SharedState()
        shared_state.client = mock_telethon_client
        group_id = await telegram_comms.get_group_id(shared_state, "TDrive")
        assert group_id == 998877

    @pytest.mark.asyncio
    async def test_upload_data_as_file(self, mock_telethon_client):
        data = b"Sample upload payload for thumbnails or maps"
        original_hash = cr.hash_bytes(data)

        mock_msg = MagicMock()
        mock_msg.id = 1234
        mock_telethon_client.send_file = AsyncMock(return_value=mock_msg)

        chunks_info = await telegram_comms.upload_data_as_file(
            client=mock_telethon_client, group_id=-100123, data_bytes=data, original_hash=original_hash
        )
        assert len(chunks_info) >= 1
        assert chunks_info[0][1] == 1234

    @pytest.mark.asyncio
    async def test_save_map_file_round_robins_worker_bots_and_falls_back(self, in_memory_db, mock_telethon_client):
        state = SharedState()
        state.active_group_index = 1
        state.loop = asyncio.get_running_loop()

        bots = []
        for idx in range(3):
            bot = AsyncMock()
            bot.is_connected = MagicMock(return_value=True)
            msg = MagicMock()
            msg.id = 800 + idx
            bot.send_message = AsyncMock(return_value=msg)
            bots.append(bot)
        state.clients_pool = bots

        mm = MetadataManager(db_handler=in_memory_db.main_db, shared_state=state)
        for i in range(3):
            await mm.save_map_file(
                mock_telethon_client, group_id=-100123, api_id=12345, map_data={str(i): {"c": [], "m": {}}}
            )

        # Each connected bot receives one map upload, main client stays idle
        assert all(bot.send_message.await_count == 1 for bot in bots)
        mock_telethon_client.send_message.assert_not_awaited()

        # When clients_pool is empty, fall back to the provided main client
        state.clients_pool = []
        fallback_msg = MagicMock()
        fallback_msg.id = 900
        mock_telethon_client.send_message = AsyncMock(return_value=fallback_msg)
        res_id = await mm.save_map_file(
            mock_telethon_client, group_id=-100123, api_id=12345, map_data={"fb": {"c": [], "m": {}}}
        )
        assert mock_telethon_client.send_message.await_count == 1
        assert res_id == utils.encode_global_msg_id(1, 900)

    def test_queue_repository_complete_sub_task_single_transaction(self, in_memory_db):
        from core_app.infrastructure.database.transfer_db.queue_repository import QueueRepository
        from core_app.application.transfer.transfer_controller import TransferController

        repo = QueueRepository(in_memory_db.transfer_db)
        repo.create_main_task(
            {
                "task_id": "m_single",
                "type": "upload",
                "is_folder": False,
                "status": "transferring",
                "total_size": 100,
                "created_at": 1.0,
                "updated_at": 1.0,
                "local_path": "/a.txt",
                "remote_id": 1,
            }
        )
        repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "m_single",
                    "main_task_id": "m_single",
                    "status": "transferring",
                    "local_path": "/a.txt",
                    "remote_id": 1,
                    "total_size": 100,
                    "file_hash": "h1",
                    "file_details": None,
                }
            ]
        )

        ctrl = TransferController()
        ctrl.queue_repo = repo
        ctrl.mark_sub_task_completed("m_single", "m_single")
        task = repo.get_task("m_single")
        assert task["status"] == "completed"

        # Folder child completion preserves parent status when parent is still transferring
        repo.create_main_task(
            {
                "task_id": "m_dir",
                "type": "upload",
                "is_folder": True,
                "status": "transferring",
                "total_size": 200,
                "created_at": 1.0,
                "updated_at": 1.0,
                "local_path": "/dir",
                "remote_id": 1,
            }
        )
        repo.create_sub_tasks_bulk(
            [
                {
                    "sub_task_id": "sub_dir_1",
                    "main_task_id": "m_dir",
                    "status": "transferring",
                    "local_path": "/dir/x.txt",
                    "remote_id": 2,
                    "total_size": 100,
                    "file_hash": "h2",
                    "file_details": None,
                }
            ]
        )
        ctrl.mark_sub_task_completed("m_dir", "sub_dir_1")
        dir_task = repo.get_task("m_dir")
        assert dir_task["status"] == "transferring"
        assert dir_task["child_tasks"]["sub_dir_1"]["status"] == "completed"

    def test_transaction_logger_batch_single_fsync_and_replay(self, tmp_path):
        """TransactionLogger.batch() buffers records and replays all entries cleanly."""
        import sqlite3

        log_path = str(tmp_path / "batch_tx.bin")
        logger_inst = TransactionLogger(log_path=log_path)

        fsync_count = 0
        orig_fsync = os.fsync

        def spy_fsync(fd):
            nonlocal fsync_count
            fsync_count += 1
            return orig_fsync(fd)

        with patch("core_app.infrastructure.database.main_db.transaction_logger.os.fsync", side_effect=spy_fsync):
            with logger_inst.batch():
                for i in range(50):
                    logger_inst.append("INSERT INTO items (id, val) VALUES (?, ?)", (i, f"v_{i}"))
                assert fsync_count == 0
                assert not os.path.exists(log_path)

        assert fsync_count == 1
        assert os.path.exists(log_path)

        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT)")
        logger_inst.replay(conn)
        rows = conn.execute("SELECT COUNT(*) FROM items").fetchone()
        assert rows[0] == 50
        conn.close()

    @pytest.mark.asyncio
    async def test_metadata_manager_handle_deletion_batches_tdm_maps(self, in_memory_db):
        """handle_deletion fetches uncached TDM maps in 100-item batches and coalesces background sync."""
        import json
        import zlib
        import base64

        main_db = in_memory_db.main_db
        shared_state = SharedState()
        shared_state.api_id = 123456
        shared_state.group_id = -100111
        shared_state.group_id_map = {1: -100111}
        shared_state.is_logged_in = True
        mm = MetadataManager(main_db, shared_state)

        key = cr.generate_key_from_api_id(str(shared_state.api_id))
        messages_by_raw_id = {}
        deletion_results = []

        for idx in range(150):
            map_raw_id = 5000 + idx
            chunk_gid = utils.encode_global_msg_id(1, 10000 + idx)
            map_gid = utils.encode_global_msg_id(1, map_raw_id)
            payload = {str(idx): {"c": [[1, chunk_gid, f"h_{idx}"]], "m": {}}}
            encrypted = cr.encrypt(zlib.compress(json.dumps(payload).encode("utf-8")), key)
            msg_obj = MagicMock()
            msg_obj.id = map_raw_id
            msg_obj.text = "TDM:" + base64.b64encode(encrypted).decode("utf-8")
            messages_by_raw_id[map_raw_id] = msg_obj
            deletion_results.append(
                {
                    "orphan": True,
                    "file_id": idx,
                    "map_msg_id_to_delete": map_gid,
                }
            )

        # Keep one map cached to ensure cached entries are used and evicted without RPC
        cached_raw = 5000
        cached_gid = utils.encode_global_msg_id(1, cached_raw)
        mm._map_cache[cached_gid] = {"0": {"c": [[1, utils.encode_global_msg_id(1, 10000), "h_0"]], "m": {}}}

        client = MagicMock()

        async def fake_get_messages(gid, ids=None):
            return [messages_by_raw_id.get(mid) for mid in (ids or [])]

        client.get_messages = AsyncMock(side_effect=fake_get_messages)
        client.delete_messages = AsyncMock()

        await mm.handle_deletion(client, -100111, shared_state.api_id, deletion_results)

        # 149 uncached maps -> 2 get_messages calls (100 + 49), cached map served from _map_cache and evicted
        assert client.get_messages.await_count == 2
        assert cached_gid not in mm._map_cache

        deleted_raw_ids = set()
        for call in client.delete_messages.await_args_list:
            assert call.args[0] == -100111
            deleted_raw_ids.update(call.args[1])
        assert len(deleted_raw_ids) == 300

        # Background sync coalescing when lock is held
        shared_state.client = client
        mm.sync_db_to_cloud = AsyncMock()
        async with mm._lock:
            await mm._trigger_background_sync()
            assert mm._sync_pending is True
            mm.sync_db_to_cloud.assert_not_awaited()
        await mm._trigger_background_sync()
        mm.sync_db_to_cloud.assert_awaited_once()

    def test_in_memory_db_concurrent_reads_and_batch_write_thread_safety(self, in_memory_db):
        """Concurrent reader threads + batch_write mutations on :memory: main_db must stay race-free."""
        import concurrent.futures
        from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository

        main_db = in_memory_db.main_db
        folder_repo = FolderRepository(main_db)
        errors_caught = []

        def writer_worker():
            try:
                for i in range(25):
                    with main_db.batch_write():
                        folder_repo.add_folder(1, f"concurrent_dir_{i}")
            except Exception as exc:
                errors_caught.append(exc)

        def reader_worker():
            try:
                for _ in range(60):
                    folder_repo.get_folder_tree()
                    folder_repo.get_folder_contents(1)
            except Exception as exc:
                errors_caught.append(exc)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(writer_worker)] + [pool.submit(reader_worker) for _ in range(3)]
            for fut in futs:
                fut.result()

        assert errors_caught == []


class TestFormatVerSchemaAndRepository:
    def test_main_add_files_format_ver_migration_idempotent(self, in_memory_db):
        from core_app.migrations.schema_migrations import _migrate_main_add_files_format_ver

        conn = in_memory_db.main_db._get_conn()
        _migrate_main_add_files_format_ver(conn.cursor())
        _migrate_main_add_files_format_ver(conn.cursor())
        cols = {row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
        assert "format_ver" in cols
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(files)").fetchall()}
        assert "idx_files_format_ver" in indexes

    def test_file_repository_format_ver_crud(self, in_memory_db):
        main_db = in_memory_db.main_db
        repo = FileRepository(main_db)

        fid_standalone = repo.insert_file_content("h_stand", 128.0, format_ver="2.8.1")
        row_s = main_db._get_conn().execute("SELECT format_ver FROM files WHERE id = ?", (fid_standalone,)).fetchone()
        assert row_s["format_ver"] == "2.8.1"

        fid1, ui1 = repo.add_file(1, "a.bin", time.time(), file_hash="h_a", size=10.0, format_ver="2.5.0")
        fid2, ui2 = repo.add_file(1, "b.bin", time.time(), file_hash="h_b", size=20.0)
        details1 = repo.get_file_details(ui1)
        details2 = repo.get_file_details(ui2)
        assert details1["format_ver"] == "2.5.0"
        assert details2["format_ver"] is None

        repo.update_file_format_ver(fid2, "2.8.1")
        assert repo.get_file_details(ui2)["format_ver"] == "2.8.1"

        # Empty batch is a safe no-op.
        repo.update_file_format_vers_batch([])
        repo.update_file_format_vers_batch([(fid1, "2.8.1"), (fid2, "2.9.0")])
        assert repo.get_file_details(ui1)["format_ver"] == "2.8.1"
        assert repo.get_file_details(ui2)["format_ver"] == "2.9.0"

        repo.update_file_map_and_format_ver(fid1, 7777, "3.0.0")
        updated = repo.get_file_details(ui1)
        assert updated["map_msg_id"] == 7777
        assert updated["format_ver"] == "3.0.0"


class TestSourceHashSchemaAndRepository:
    def test_main_add_files_source_hash_migration_idempotent(self, in_memory_db):
        from core_app.migrations.schema_migrations import _migrate_main_add_files_source_hash

        conn = in_memory_db.main_db._get_conn()
        _migrate_main_add_files_source_hash(conn.cursor())
        _migrate_main_add_files_source_hash(conn.cursor())
        cols = {row[1] for row in conn.execute("PRAGMA table_info(files)").fetchall()}
        assert "source_hash" in cols
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(files)").fetchall()}
        assert "idx_files_source_hash" in indexes

    def test_file_repository_source_hash_crud_and_non_clobber_backfill(self, in_memory_db):
        main_db = in_memory_db.main_db
        repo = FileRepository(main_db)

        fid_s = repo.insert_file_content("h_remux_s", 128.0, source_hash="h_orig_s")
        row_s = main_db._get_conn().execute("SELECT source_hash FROM files WHERE id = ?", (fid_s,)).fetchone()
        assert row_s["source_hash"] == "h_orig_s"
        assert repo.find_file_by_source_hash("h_orig_s") == fid_s
        assert repo.find_file_by_source_hash("missing") is None
        assert repo.find_file_by_hash("h_orig_s") is None

        fid1, ui1 = repo.add_file(1, "vid1.mp4", time.time(), file_hash="h_remux_1", size=100.0, source_hash="h_orig_1")
        fid2, ui2 = repo.add_file(1, "vid2.mp4", time.time(), file_hash="h_remux_2", size=200.0)
        assert repo.get_file_details(ui1)["source_hash"] == "h_orig_1"
        assert repo.get_file_details(ui2)["source_hash"] is None

        # Backfill updates NULL row only; never overwrites an existing source_hash.
        repo.update_file_source_hash(fid2, "h_orig_2")
        repo.update_file_source_hash(fid1, "h_should_not_replace")
        assert repo.get_file_details(ui2)["source_hash"] == "h_orig_2"
        assert repo.get_file_details(ui1)["source_hash"] == "h_orig_1"
        assert repo.find_file_by_source_hash("h_orig_2") == fid2
