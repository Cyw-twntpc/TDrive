"""Tests for the v2 minimum compatibility floor and external core_app/migrations/ architecture."""

import base64
import gzip
import hashlib
import json
import os
import zlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from core_app.application.auth.auth_service import AuthService
from core_app.application.auth.session_manager import SessionManager
from core_app.application.file_system.preview_cache_manager import PreviewCacheManager
from core_app.application.preview.buffer import StreamBuffer
from core_app.application.transfer.dispatcher import TransferDispatcher
from core_app.core import crypto_handler
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.share_db.share_database import ShareDatabaseConnection
from core_app.infrastructure.local_fs import file_processor
from core_app.infrastructure.telegram import telegram_comms
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.infrastructure.telegram.share_metadata_manager import ShareMetadataManager
from core_app.migrations import (
    CURRENT_DATA_VERSION,
    MIN_SUPPORTED_DATA_VERSION,
    SchemaMigration,
    clear_legacy_key_providers,
    clear_runtime_schema_migrations,
    crypto_migrations,
    decrypt_secure_payload_with_status,
    decrypt_with_migrations,
    derive_v200_cloud_db_key,
    derive_v200_file_chunk_key,
    derive_v200_local_key,
    migrate_info_json_if_legacy,
    migrate_secure_file_if_legacy,
    register_legacy_key_provider,
    register_schema_migration,
    register_v200_legacy_key_providers,
)


ROOT_DIR = Path(__file__).resolve().parents[3]


def _derive_v200_500k_local_key_raw(api_id: str, pepper_and_hwid: bytes) -> bytes:
    salt = hashlib.sha256(f"tdrive-salt-{api_id}".encode()).digest()
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=500_000,
        backend=default_backend(),
    )
    return kdf.derive(pepper_and_hwid)


def _encrypt_secure_blob_with_key(payload: dict, key: bytes) -> str:
    iv = os.urandom(12)
    cipher = Cipher(algorithms.AES(key), modes.GCM(iv), backend=default_backend())
    enc = cipher.encryptor()
    ct = enc.update(json.dumps(payload).encode("utf-8")) + enc.finalize()
    return base64.b64encode(iv + ct + enc.tag).decode("utf-8")


class TestV2FloorRulesAndDocs:
    def test_rules_and_migration_history_doc_enforce_v2_floor(self):
        # AGENTS.md is gitignored locally; verify it when present without breaking CI checkouts.
        agents_path = ROOT_DIR / "AGENTS.md"
        if agents_path.is_file():
            agents_text = agents_path.read_text(encoding="utf-8")
            assert (
                "Maintain backward compatibility down to `v2` stored data (`v1` legacy data is not supported)"
                in agents_text
            )
            assert "core_app/migrations/" in agents_text

        readme_path = ROOT_DIR / "core_app" / "migrations" / "README.md"
        assert readme_path.is_file()
        readme_text = readme_path.read_text(encoding="utf-8")
        assert "MIN_SUPPORTED_DATA_VERSION" in readme_text
        assert "Dropped / unsupported" in readme_text
        assert "v2.0.0 -> v2.2+" in readme_text
        assert "v2" in readme_text
        assert MIN_SUPPORTED_DATA_VERSION == 2
        assert CURRENT_DATA_VERSION == 2

    def test_v1_helpers_removed_and_legacy_rejected_when_providers_cleared(self, tmp_path):
        # No inline legacy constants or helper functions remain in crypto_handler
        for removed in (
            "LEGACY_LOCAL_PBKDF2_ITERATIONS",
            "LEGACY_CLOUD_PBKDF2_ITERATIONS",
            "LEGACY_CLOUD_SALT",
            "generate_legacy_key_from_api_id",
            "generate_legacy_key",
            "decrypt_with_fallback",
        ):
            assert not hasattr(crypto_handler, removed)

        # Clearing providers must NOT auto-repopulate v2.0.0 providers on decrypt calls
        clear_legacy_key_providers()
        crypto_handler.clear_key_caches()
        try:
            with (
                patch("keyring.get_password", return_value="pepper"),
                patch("keyring.set_password"),
                patch("machineid.id", return_value="HWID-1"),
            ):
                key_500k = _derive_v200_500k_local_key_raw("123456", b"pepperHWID-1")
                legacy_blob = _encrypt_secure_blob_with_key({"api_id": "123456"}, key_500k)
                assert crypto_handler.decrypt_secure_data(legacy_blob, "123456") is None
                assert decrypt_secure_payload_with_status(legacy_blob, "123456") == (None, False)

            legacy_cloud_ct = crypto_handler.encrypt(b"snapshot", derive_v200_cloud_db_key("999"))
            with pytest.raises(ValueError):
                decrypt_with_migrations(
                    legacy_cloud_ct, crypto_handler.generate_key_from_api_id("999"), "cloud_db", "999"
                )

            file_hash = "0123456789abcdef" * 4
            legacy_chunk_key = derive_v200_file_chunk_key(file_hash[:32], file_hash[-32:])
            legacy_chunk_ct = crypto_handler.encrypt(b"chunk", legacy_chunk_key)
            with pytest.raises(ValueError):
                decrypt_with_migrations(
                    legacy_chunk_ct,
                    crypto_handler.generate_key(file_hash[:32], file_hash[-32:]),
                    "file_chunk",
                    file_hash[:32],
                    file_hash[-32:],
                )

            out = tmp_path / "chunk.bin"
            out.write_bytes(b"\x00" * 5)
            with pytest.raises(ValueError):
                file_processor.decrypt_bytes_and_write(
                    legacy_chunk_ct,
                    str(out),
                    crypto_handler.generate_key(file_hash[:32], file_hash[-32:]),
                    0,
                    file_hash=file_hash,
                )
        finally:
            register_v200_legacy_key_providers()
            crypto_handler.clear_key_caches()


class TestV2BaselineAndExternalMigrationHooks:
    @pytest.mark.asyncio
    async def test_v2_baseline_roundtrips_across_cloud_stream_and_cache(self, in_memory_db, tmp_path):
        db = in_memory_db.main_db
        share_db = in_memory_db.share_db
        state = SharedState()
        state.api_id = 333444
        state.active_group_index = 1
        state.group_id_map = {1: -100333}
        mgr = MetadataManager(db, state)
        smgr = ShareMetadataManager(share_db, state)

        # v2 map TDM decode
        v2_cloud_key = crypto_handler.generate_key_from_api_id(str(state.api_id))
        map_dict = {"hash": "f" * 64, "size": 5, "chunks": [[1, (1 << 32) | 50, "h"]]}
        tdm_bytes = crypto_handler.encrypt(zlib.compress(json.dumps(map_dict).encode("utf-8")), v2_cloud_key)
        tdm_msg = MagicMock(id=101, text="TDM:" + base64.b64encode(tdm_bytes).decode("utf-8"))
        client = MagicMock()
        client.get_messages = AsyncMock(return_value=[tdm_msg])
        assert await mgr.fetch_map_file(client, state.api_id, (1 << 32) | 101) == map_dict

        # v2 share DB snapshot restore
        sql_dump = "INSERT INTO shares VALUES (1, 'tok_v2', 'ShareV2', 50, -1001, 1, 0, 1, 100.0, '[]', 1000.0);"
        share_snap = crypto_handler.encrypt(gzip.compress(sql_dump.encode("utf-8")), v2_cloud_key)
        s_msg = MagicMock(id=88)
        s_msg.download_media = AsyncMock(return_value=share_snap)
        assert await smgr._restore_db_from_snapshot(s_msg, -100333, state.api_id, share_db._get_conn()) is True

        # v2 file chunk & PreviewCacheManager & StreamBuffer roundtrip
        file_hash = "fedcba9876543210" * 4
        v2_chunk_key = crypto_handler.generate_key(file_hash[:32], file_hash[-32:])
        plaintext = b"v2 baseline payload!"
        v2_chunk_ct = crypto_handler.encrypt(plaintext, v2_chunk_key)

        dl_msg = MagicMock()
        dl_msg.download_media = AsyncMock(return_value=v2_chunk_ct)
        client.get_messages = AsyncMock(return_value=[dl_msg])
        assert await telegram_comms.download_data_as_bytes(client, -100333, [1], file_hash) == plaintext

        cache_mgr = PreviewCacheManager(db_path=str(tmp_path / "cache_v2.db"))
        try:
            cache_mgr.put_chunk(5, 0, v2_chunk_ct, "video_chunk", file_hash, len(plaintext))
            assert cache_mgr.get_chunk(5, 0, file_hash) == plaintext
        finally:
            cache_mgr.close()

        state.client = MagicMock(is_connected=MagicMock(return_value=True))
        buf = StreamBuffer(state, preview_cache=MagicMock())
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.download_encrypted_chunk",
            AsyncMock(return_value=v2_chunk_ct),
        ):
            assert (
                await buf._download_chunk_from_candidates(11, 0, file_hash, {1: (1 << 32) | 1}, "video_chunk")
                == plaintext
            )

    def test_external_migrations_execute_for_v3_without_main_body_coupling(self):
        clear_runtime_schema_migrations()
        clear_legacy_key_providers()
        try:
            # 1. Schema migration v3 on main_db & share_db
            register_schema_migration(
                "main_db",
                SchemaMigration(
                    version=3,
                    name="add_v3_tag_col_main",
                    apply=lambda cur: (
                        cur.execute("ALTER TABLE folders ADD COLUMN v3_tag TEXT DEFAULT ''")
                        if "v3_tag" not in {r[1] for r in cur.execute("PRAGMA table_info(folders)").fetchall()}
                        else None
                    ),
                ),
            )
            register_schema_migration(
                "share_db",
                SchemaMigration(
                    version=3,
                    name="add_v3_tag_col_share",
                    apply=lambda cur: (
                        cur.execute("ALTER TABLE shares ADD COLUMN v3_tag TEXT DEFAULT ''")
                        if "v3_tag" not in {r[1] for r in cur.execute("PRAGMA table_info(shares)").fetchall()}
                        else None
                    ),
                ),
            )
            DatabaseConnection._instance = None
            ShareDatabaseConnection._instance = None
            main_db = DatabaseConnection()
            share_db = ShareDatabaseConnection()
            assert "v3_tag" in {r[1] for r in main_db._get_conn().execute("PRAGMA table_info(folders)").fetchall()}
            assert "v3_tag" in {r[1] for r in share_db._get_conn().execute("PRAGMA table_info(shares)").fetchall()}
            main_db.close()
            share_db.close()

            # 2. Crypto migration provider for local + cloud_db + file_chunk scopes
            prior_v2_cloud_key = crypto_handler.generate_key_from_api_id("777")
            register_legacy_key_provider(
                "cloud_db", lambda api_id: crypto_handler.generate_key_from_api_id(str(api_id))
            )
            ct = crypto_handler.encrypt(b"v2-cloud-data", prior_v2_cloud_key)
            rotated_v3_key = b"\x11" * 32
            assert decrypt_with_migrations(ct, rotated_v3_key, "cloud_db", "777") == b"v2-cloud-data"

            register_legacy_key_provider("local", lambda _api_id: b"\x22" * 32)
            local_blob = _encrypt_secure_blob_with_key({"session_string": "migrated"}, b"\x22" * 32)
            with (
                patch("keyring.get_password", return_value="new_pepper"),
                patch("keyring.set_password"),
                patch("machineid.id", return_value="NEW-HWID"),
            ):
                crypto_handler.clear_key_caches()
                assert crypto_handler.decrypt_secure_data(local_blob, "777") == {"session_string": "migrated"}
        finally:
            clear_runtime_schema_migrations()
            clear_legacy_key_providers()
            register_v200_legacy_key_providers()
            crypto_handler.clear_key_caches()
            DatabaseConnection._instance = None
            ShareDatabaseConnection._instance = None


class TestV200ToV22SeamlessCryptoMigration:
    def test_info_json_v200_migrates_atomically_via_hook_and_auth_service(self, tmp_path, monkeypatch):
        register_v200_legacy_key_providers()
        crypto_handler.clear_key_caches()
        monkeypatch.chdir(tmp_path)
        user_data_dir = tmp_path / "file" / "user_data"
        user_data_dir.mkdir(parents=True)
        info_path = user_data_dir / "info.json"

        with (
            patch("keyring.get_password", return_value="pepper"),
            patch("keyring.set_password"),
            patch("machineid.id", return_value="HWID-1"),
        ):
            legacy_key = derive_v200_local_key("123456")
            legacy_blob = _encrypt_secure_blob_with_key(
                {"api_hash": "secret_hash_v200", "group_id": -100999}, legacy_key
            )
            info_path.write_text(
                json.dumps({"api_id": 123456, "secure_data_blob": legacy_blob}),
                encoding="utf-8",
            )

            auth = AuthService(SharedState())
            api_id, api_hash = auth._get_saved_api_credentials()
            assert (api_id, api_hash) == (123456, "secret_hash_v200")

            # After seamless atomic rewrap, info.json is decryptable WITHOUT legacy providers
            rewritten = json.loads(info_path.read_text(encoding="utf-8"))
            assert rewritten["api_id"] == 123456
            assert rewritten["secure_data_blob"] != legacy_blob
            clear_legacy_key_providers()
            try:
                assert crypto_handler.decrypt_secure_data(rewritten["secure_data_blob"], "123456") == {
                    "api_hash": "secret_hash_v200",
                    "group_id": -100999,
                }
            finally:
                register_v200_legacy_key_providers()

            # Rewrap write failure still returns decrypted payload and preserves original file
            legacy_info_2 = tmp_path / "info_fail_rewrap.json"
            legacy_info_2.write_text(
                json.dumps({"api_id": 123456, "secure_data_blob": legacy_blob}),
                encoding="utf-8",
            )
            with patch("core_app.migrations.crypto_migrations._atomic_write_text", side_effect=OSError("disk full")):
                aid2, data2 = migrate_info_json_if_legacy(str(legacy_info_2))
            assert aid2 == 123456
            assert data2 == {"api_hash": "secret_hash_v200", "group_id": -100999}
            assert json.loads(legacy_info_2.read_text(encoding="utf-8"))["secure_data_blob"] == legacy_blob

            # Undecipherable info.json is preserved untouched
            corrupt_path = tmp_path / "info_corrupt.json"
            corrupt_payload = json.dumps({"api_id": 123456, "secure_data_blob": "not-valid-base64!!!"})
            corrupt_path.write_text(corrupt_payload, encoding="utf-8")
            assert migrate_info_json_if_legacy(str(corrupt_path)) == (None, None)
            assert corrupt_path.read_text(encoding="utf-8") == corrupt_payload
        crypto_handler.clear_key_caches()

    def test_session_enc_v200_migrates_atomically_via_session_manager(self, tmp_path):
        register_v200_legacy_key_providers()
        crypto_handler.clear_key_caches()
        session_path = tmp_path / "user_654321.session.enc"
        from telethon.sessions import StringSession

        expected_session_str = StringSession().save()
        with (
            patch("keyring.get_password", return_value="pepper"),
            patch("keyring.set_password"),
            patch("machineid.id", return_value="HWID-2"),
            patch.object(SessionManager, "get_session_path", return_value=str(session_path)),
        ):
            legacy_key = derive_v200_local_key("654321")
            legacy_blob = _encrypt_secure_blob_with_key({"session_string": expected_session_str}, legacy_key)
            session_path.write_text(legacy_blob, encoding="utf-8")

            loaded = SessionManager.load_session(654321)
            assert loaded.save() == expected_session_str

            rewritten_blob = session_path.read_text(encoding="utf-8")
            assert rewritten_blob != legacy_blob
            clear_legacy_key_providers()
            try:
                assert crypto_handler.decrypt_secure_data(rewritten_blob, "654321") == {
                    "session_string": expected_session_str
                }
            finally:
                register_v200_legacy_key_providers()

            # Undecipherable session file is preserved when migrate_secure_file_if_legacy fails
            bad_path = tmp_path / "bad.session.enc"
            bad_path.write_text("corrupt_blob", encoding="utf-8")
            assert migrate_secure_file_if_legacy(str(bad_path), "654321") is None
            assert bad_path.read_text(encoding="utf-8") == "corrupt_blob"
        crypto_handler.clear_key_caches()

    @pytest.mark.asyncio
    async def test_v200_cloud_db_and_file_chunk_roundtrips_including_dispatcher(self, in_memory_db, tmp_path):
        register_v200_legacy_key_providers()
        crypto_handler.clear_key_caches()
        db = in_memory_db.main_db
        share_db = in_memory_db.share_db
        state = SharedState()
        state.api_id = 445566
        state.active_group_index = 1
        state.group_id_map = {1: -100445}
        mgr = MetadataManager(db, state)
        smgr = ShareMetadataManager(share_db, state)

        v200_cloud_key = derive_v200_cloud_db_key(str(state.api_id))
        map_dict = {"hash": "a" * 64, "size": 12, "chunks": [[1, (1 << 32) | 77, "h"]]}
        tdm_bytes = crypto_handler.encrypt(zlib.compress(json.dumps(map_dict).encode("utf-8")), v200_cloud_key)
        tdm_msg = MagicMock(id=202, text="TDM:" + base64.b64encode(tdm_bytes).decode("utf-8"))
        client = MagicMock()
        client.get_messages = AsyncMock(return_value=[tdm_msg])
        assert await mgr.fetch_map_file(client, state.api_id, (1 << 32) | 202) == map_dict

        sql_dump = "INSERT INTO shares VALUES (2, 'tok_v200', 'ShareV200', 60, -1002, 1, 0, 1, 100.0, '[]', 1000.0);"
        share_snap = crypto_handler.encrypt(gzip.compress(sql_dump.encode("utf-8")), v200_cloud_key)
        s_msg = MagicMock(id=89)
        s_msg.download_media = AsyncMock(return_value=share_snap)
        assert await smgr._restore_db_from_snapshot(s_msg, -100445, state.api_id, share_db._get_conn()) is True
        row = share_db._get_conn().execute("SELECT title FROM shares WHERE share_token='tok_v200'").fetchone()
        assert row is not None and row[0] == "ShareV200"

        # v2.0.0 file chunk encrypted with SHA256(password + salt)
        file_hash = "0011223344556677" * 4
        v200_chunk_key = derive_v200_file_chunk_key(file_hash[:32], file_hash[-32:])
        plaintext = b"v2.0.0 legacy chunk content!"
        v200_chunk_ct = crypto_handler.encrypt(plaintext, v200_chunk_key)
        v22_key = crypto_handler.generate_key(file_hash[:32], file_hash[-32:])

        # 1) file_processor.decrypt_bytes_and_write with file_hash
        out_fp = tmp_path / "fp_out.bin"
        out_fp.write_bytes(b"\x00" * len(plaintext))
        file_processor.decrypt_bytes_and_write(v200_chunk_ct, str(out_fp), v22_key, 0, file_hash=file_hash)
        assert out_fp.read_bytes() == plaintext

        # 2) TransferDispatcher.dispatch_download end-to-end
        dl_msg = MagicMock(id=77)
        client.get_messages = AsyncMock(return_value=[dl_msg])
        client.is_connected = MagicMock(return_value=True)
        state.client = client
        state.clients_pool = []
        save_path = tmp_path / "dispatched_v200.bin"
        file_details = {
            "hash": file_hash,
            "size": len(plaintext),
            "chunks": [
                {
                    "part_num": 1,
                    "message_id": (1 << 32) | 77,
                    "part_hash": crypto_handler.hash_bytes(v200_chunk_ct),
                }
            ],
        }
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.download_single_chunk",
            AsyncMock(return_value=v200_chunk_ct),
        ):
            await TransferDispatcher.dispatch_download(state, file_details=file_details, save_path=str(save_path))
        assert save_path.read_bytes() == plaintext

        # 3) PreviewCacheManager, StreamBuffer, and telegram_comms.download_data_as_bytes
        dl_msg.download_media = AsyncMock(return_value=v200_chunk_ct)
        assert await telegram_comms.download_data_as_bytes(client, -100445, [1], file_hash) == plaintext

        cache_mgr = PreviewCacheManager(db_path=str(tmp_path / "cache_v200.db"))
        try:
            cache_mgr.put_chunk(9, 0, v200_chunk_ct, "video_chunk", file_hash, len(plaintext))
            assert cache_mgr.get_chunk(9, 0, file_hash) == plaintext
        finally:
            cache_mgr.close()

        buf = StreamBuffer(state, preview_cache=MagicMock())
        with patch(
            "core_app.infrastructure.telegram.telegram_comms.download_encrypted_chunk",
            AsyncMock(return_value=v200_chunk_ct),
        ):
            assert (
                await buf._download_chunk_from_candidates(12, 0, file_hash, {1: (1 << 32) | 1}, "video_chunk")
                == plaintext
            )

    def test_decrypt_secure_payload_rejects_non_dict_json_and_caches_v200_kdfs(self):
        register_v200_legacy_key_providers()
        crypto_handler.clear_key_caches()
        with (
            patch("keyring.get_password", return_value="pepper"),
            patch("keyring.set_password"),
            patch("machineid.id", return_value="HWID-3"),
        ):
            # Non-dict JSON payloads (list) and invalid types return (None, False)
            cur_key = crypto_handler._get_encryption_key("111222")
            iv = os.urandom(12)
            cipher = Cipher(algorithms.AES(cur_key), modes.GCM(iv), backend=default_backend())
            enc = cipher.encryptor()
            ct = enc.update(b'["not", "a", "dict"]') + enc.finalize()
            list_blob = base64.b64encode(iv + ct + enc.tag).decode("utf-8")
            assert decrypt_secure_payload_with_status(list_blob, "111222") == (None, False)
            assert decrypt_secure_payload_with_status(None, "111222") == (None, False)  # type: ignore[arg-type]

            # LRU caches for v2.0.0 KDFs record cache hits and clear via crypto_handler.clear_key_caches()
            k1 = derive_v200_local_key("111222")
            k2 = derive_v200_local_key("111222")
            assert k1 == k2
            assert crypto_migrations._derive_v200_local_pbkdf2_key.cache_info().hits >= 1

            c1 = derive_v200_cloud_db_key("111222")
            c2 = derive_v200_cloud_db_key("111222")
            assert c1 == c2
            assert crypto_migrations._derive_v200_cloud_db_pbkdf2_key.cache_info().hits >= 1

            crypto_handler.clear_key_caches()
            assert crypto_migrations._derive_v200_local_pbkdf2_key.cache_info().currsize == 0
            assert crypto_migrations._derive_v200_cloud_db_pbkdf2_key.cache_info().currsize == 0
