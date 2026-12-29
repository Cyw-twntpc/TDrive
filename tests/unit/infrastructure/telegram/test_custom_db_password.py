"""Unit tests for optional custom cloud DB encryption passwords."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
import struct
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

from core_app.application.auth.auth_service import AuthService
from core_app.core import crypto_handler as cr
from core_app.core.errors import ErrorCode
from core_app.core.shared_state import SharedState
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.telegram.metadata_manager import MetadataManager
from core_app.infrastructure.telegram.snapshot_cache import clear_snapshot_cache
from core_app.infrastructure.telegram.snapshot_chain import ScannedMessage, build_restore_plan
from core_app.infrastructure.telegram.snapshot_codec import (
    FLAG_CUSTOM_PASSWORD,
    KIND_BASE,
    KIND_DELTA,
    decode_base_envelope,
    encode_base_envelope,
    format_snapshot_caption,
    pack_delta_envelope,
    parse_envelope_header,
    parse_snapshot_caption,
)
from core_app.presentation.web_bridge.service_mixins.system_ingest_mixin import SystemIngestServiceMixin


class _FakeTelegramStore:
    """In-memory Telegram storage group double supporting send_file, delete_messages, and search."""

    def __init__(self):
        self._next_id = 100
        self.messages: dict[int, list[MagicMock]] = {}
        self.deleted: list[tuple[int, list[int]]] = []
        self.fail_next_send = False

    def _make_msg(self, gid: int, msg_id: int, text: str, payload: bytes, ts: float):
        msg = MagicMock()
        msg.id = msg_id
        msg.text = text
        msg.date = datetime.fromtimestamp(ts, tz=timezone.utc)
        msg.download_media = AsyncMock(return_value=payload)
        return msg

    async def send_file(self, gid: int, file=None, caption: str = ""):
        if self.fail_next_send:
            self.fail_next_send = False
            raise RuntimeError("simulated upload failure")
        payload = file.read() if hasattr(file, "read") else bytes(file)
        mid = self._next_id
        self._next_id += 1
        msg = self._make_msg(gid, mid, caption, payload, float(mid))
        self.messages.setdefault(gid, []).append(msg)
        return msg

    async def delete_messages(self, gid: int, ids: list[int]):
        self.deleted.append((gid, list(ids)))
        id_set = set(ids)
        self.messages[gid] = [m for m in self.messages.get(gid, []) if m.id not in id_set]

    async def get_messages(self, gid: int, limit: int = 10, search: str | None = None):
        msgs = list(reversed(self.messages.get(gid, [])))
        if search:
            msgs = [m for m in msgs if search in (m.text or "")]
        return msgs[:limit]

    def iter_messages(self, gid: int, limit: int = 50):
        async def _gen():
            for m in list(reversed(self.messages.get(gid, [])))[:limit]:
                yield m

        return _gen()

    def build_client(self) -> MagicMock:
        client = MagicMock()
        client.is_connected = MagicMock(return_value=True)
        client.send_file = AsyncMock(side_effect=self.send_file)
        client.delete_messages = AsyncMock(side_effect=self.delete_messages)
        client.get_messages = AsyncMock(side_effect=self.get_messages)
        client.iter_messages = MagicMock(side_effect=self.iter_messages)
        return client


class _FakeDbManager:
    """Fake cloud DB manager that accepts only one expected password."""

    DB_LABEL = "FakeDB"

    def __init__(self, state: SharedState, expected_password: str):
        self._state = state
        self._expected_password = expected_password
        self.last_init_password_required = False
        self.initialize_calls = 0

    async def initialize_db(self, client, group_id=None, api_id=None):
        self.initialize_calls += 1
        if self._state.db_encryption_password == self._expected_password:
            self.last_init_password_required = False
            return True
        self.last_init_password_required = True
        return False


class _SystemHarness(SystemIngestServiceMixin):
    """Minimal service harness exposing the system/ingest mixin for unit tests."""

    def __init__(self, auth_service, shared_state, metadata_manager, share_manager=None, forward_manager=None):
        self._auth_service = auth_service
        self._shared_state = shared_state
        self.metadata_manager = metadata_manager
        self.share_metadata_manager = share_manager
        self.forward_metadata_manager = forward_manager
        self.background_started = 0

    async def start_background_services(self):
        self.background_started += 1


def _make_pages(count: int, seed: int = 0, page_size: int = 4096) -> bytes:
    chunks = []
    for idx in range(count):
        tag = f"p{idx:04d}-s{seed:04d}:".encode("ascii")
        chunks.append((tag * ((page_size // len(tag)) + 1))[:page_size])
    return b"".join(chunks)


def _make_sqlite_raw() -> bytes:
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA page_size=4096")
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.execute("INSERT INTO t VALUES ('hello')")
    conn.commit()
    raw = conn.serialize(name="main")
    conn.close()
    return raw


def _make_state(*, api_id: int = 123456, group_id: int = -1001) -> SharedState:
    state = SharedState(loop=asyncio.get_running_loop())
    state.api_id = api_id
    state.api_hash = "hash"
    state.group_id = group_id
    state.group_id_map = {1: group_id}
    state.active_group_index = 1
    state.is_logged_in = True
    return state


class TestCloudDbKeyDerivation:
    def test_default_empty_password_matches_legacy_key(self):
        cr.clear_key_caches()
        legacy = cr.generate_key_from_api_id("123456")
        assert cr.generate_cloud_db_key("123456") == legacy
        assert cr.generate_cloud_db_key("123456", None) == legacy
        assert cr.generate_cloud_db_key("123456", "") == legacy

    def test_custom_password_kdf_isolation_and_cache_clear(self):
        cr.clear_key_caches()
        legacy = cr.generate_key_from_api_id("123456")
        custom = cr.generate_cloud_db_key("123456", "secret-pass")
        assert len(custom) == 32
        assert custom == cr.generate_cloud_db_key("123456", "secret-pass")
        assert custom != legacy
        assert cr.generate_cloud_db_key("123456", "secret-pass2") != custom
        # Password whitespace is significant and must not be stripped.
        assert cr.generate_cloud_db_key("123456", " secret-pass ") != custom

        salt = hashlib.sha256(b"tdrive-cloud-db-custom-v1:123456").digest()
        kdf = PBKDF2HMAC(
            algorithm=hashes.SHA256(),
            length=32,
            salt=salt,
            iterations=cr.PBKDF2_ITERATIONS,
            backend=cr.default_backend(),
        )
        assert custom == kdf.derive(b"123456:secret-pass")

        cr.clear_key_caches()
        assert cr.generate_cloud_db_key.cache_info().currsize == 0

    def test_unknown_envelope_flags_are_rejected(self):
        raw = _make_pages(2, seed=1)
        with pytest.raises(ValueError):
            encode_base_envelope(raw, epoch_id=1, flags=0x0002)
        with pytest.raises(ValueError):
            pack_delta_envelope(
                raw,
                epoch_id=1,
                seq=1,
                prev_sha256=hashlib.sha256(raw).digest(),
                dirty_indices=[],
                dirty_pages=[],
                target_pages=2,
                flags=0x0002,
            )
        bad_header = struct.pack(
            "!4sHBBQIIII32s32s",
            b"TDDB",
            1,
            KIND_BASE,
            1,
            1,
            0,
            4096,
            1,
            0x0002,
            b"\x00" * 32,
            b"\x00" * 32,
        )
        with pytest.raises(ValueError):
            parse_envelope_header(bad_header + b"payload")


class TestSnapshotCodecCustomPasswordFlags:
    def test_base_and_delta_flags_roundtrip(self):
        raw = _make_sqlite_raw()
        base_env = encode_base_envelope(raw, epoch_id=7, flags=FLAG_CUSTOM_PASSWORD)
        header, decoded = decode_base_envelope(base_env)
        assert header.flags == FLAG_CUSTOM_PASSWORD
        assert decoded == raw

        delta_env = pack_delta_envelope(
            raw,
            epoch_id=7,
            seq=1,
            prev_sha256=hashlib.sha256(raw).digest(),
            dirty_indices=[0],
            dirty_pages=[raw[:4096]],
            target_pages=len(raw) // 4096,
            flags=FLAG_CUSTOM_PASSWORD,
        )
        delta_header, _payload = parse_envelope_header(delta_env)
        assert delta_header.flags == FLAG_CUSTOM_PASSWORD
        assert delta_header.seq == 1

    def test_password_protected_captions_roundtrip(self):
        base_tag = "#tdrive_db_snapshot"
        delta_tag = "#tdrive_db_delta"
        epoch = 0x0000ABCDEF012345

        base_cap = format_snapshot_caption(base_tag, kind=KIND_BASE, epoch_id=epoch, seq=0, password_protected=True)
        delta_cap = format_snapshot_caption(delta_tag, kind=KIND_DELTA, epoch_id=epoch, seq=3, password_protected=True)
        assert base_cap.endswith(" p=1")
        assert delta_cap.endswith(" p=1")
        parsed_base = parse_snapshot_caption(base_cap, base_tag=base_tag, delta_tag=delta_tag)
        parsed_delta = parse_snapshot_caption(delta_cap, base_tag=base_tag, delta_tag=delta_tag)
        assert parsed_base is not None and parsed_base.password_protected is True
        assert parsed_delta is not None and parsed_delta.password_protected is True

        default_cap = format_snapshot_caption(base_tag, kind=KIND_BASE, epoch_id=epoch, seq=0)
        assert " p=" not in default_cap
        parsed_default = parse_snapshot_caption(default_cap, base_tag=base_tag, delta_tag=delta_tag)
        assert parsed_default is not None and parsed_default.password_protected is False
        legacy = parse_snapshot_caption("#tdrive_db_snapshot", base_tag=base_tag, delta_tag=delta_tag)
        assert legacy is not None and legacy.is_legacy is True and legacy.password_protected is False

    def test_restore_plan_marks_candidate_protected_if_base_or_delta_has_marker(self):
        base_tag = "#tdrive_db_snapshot"
        delta_tag = "#tdrive_db_delta"
        epoch = 0x1111

        def _msg(mid: int, ts: float, text: str) -> ScannedMessage:
            return ScannedMessage(group_id=-1001, msg_id=mid, date_ts=ts, text=text, raw_msg={"id": mid})

        scanned_delta_only = [
            _msg(1, 100.0, format_snapshot_caption(base_tag, kind=KIND_BASE, epoch_id=epoch, seq=0)),
            _msg(
                2,
                110.0,
                format_snapshot_caption(delta_tag, kind=KIND_DELTA, epoch_id=epoch, seq=1, password_protected=True),
            ),
        ]
        plan = build_restore_plan(scanned_delta_only, base_tag=base_tag, delta_tag=delta_tag)
        assert plan.candidates[0].password_protected is True

        scanned_plain = [
            _msg(3, 200.0, format_snapshot_caption(base_tag, kind=KIND_BASE, epoch_id=0x2222, seq=0)),
        ]
        plan_plain = build_restore_plan(scanned_plain, base_tag=base_tag, delta_tag=delta_tag)
        assert plan_plain.candidates[0].password_protected is False


class TestLockedStartupRestore:
    @pytest.mark.asyncio
    async def test_missing_and_wrong_password_never_fall_back_to_cold_backup(self, in_memory_db):
        db = in_memory_db["main_db"]
        state = _make_state()
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()
        state.client = client

        # Old default-key cold backup, then a newer custom-password base without purging the old base.
        state.db_encryption_password = None
        FolderRepository(db).add_folder(1, "LegacyCold")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        cold_id = mgr._last_snapshot_msg_id

        state.db_encryption_password = "correct-pass"
        FolderRepository(db).add_folder(1, "NewProtected")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456, force_base=True) is True
        protected_id = mgr._last_snapshot_msg_id
        assert protected_id != cold_id

        captions = {m.id: m.text for m in store.messages[-1001]}
        assert " p=1" not in captions[cold_id]
        assert captions[protected_id].endswith(" p=1")

        # Simulate a fresh machine with local-only data proving no cold-backup fallback overwrites it.
        clear_snapshot_cache()
        mgr.reset_state()
        FolderRepository(db).add_folder(1, "LocalSentinel")

        for msg in store.messages[-1001]:
            msg.download_media.reset_mock()

        # Missing password: detect lock without downloading or restoring anything.
        state.db_encryption_password = None
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=123456) is False
        assert mgr.last_init_password_required is True
        names = [r[0] for r in db._get_conn().execute("SELECT name FROM folders").fetchall()]
        assert "LocalSentinel" in names
        assert sum(m.download_media.await_count for m in store.messages[-1001]) == 0

        # Wrong password: decrypt error maps to password_required and never tries the unencrypted cold backup.
        state.db_encryption_password = "wrong-pass"
        clear_snapshot_cache()
        mgr.reset_state()
        for msg in store.messages[-1001]:
            msg.download_media.reset_mock()
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=123456) is False
        assert mgr.last_init_password_required is True
        names = [r[0] for r in db._get_conn().execute("SELECT name FROM folders").fetchall()]
        assert "LocalSentinel" in names
        protected_msg = next(m for m in store.messages[-1001] if m.id == protected_id)
        cold_msg = next(m for m in store.messages[-1001] if m.id == cold_id)
        assert protected_msg.download_media.await_count == 1
        assert cold_msg.download_media.await_count == 0

        # Correct password: restore succeeds from the protected newest base.
        state.db_encryption_password = "correct-pass"
        clear_snapshot_cache()
        mgr.reset_state()
        assert await mgr.initialize_db(client, group_id=[-1001], api_id=123456) is True
        assert mgr.last_init_password_required is False
        names = [r[0] for r in db._get_conn().execute("SELECT name FROM folders").fetchall()]
        assert "NewProtected" in names
        assert "LegacyCold" in names
        assert mgr._base_msg_ref == (-1001, protected_id)

    @pytest.mark.asyncio
    async def test_db_locked_hard_guards_background_and_cloud_sync(self, in_memory_db):
        db = in_memory_db["main_db"]
        state = _make_state()
        state.db_locked = True
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        assert await mgr.sync_db_to_cloud(client, -1001, 123456, force_base=True, purge_old_bases=True) is False
        assert client.send_file.await_count == 0
        assert await mgr._trigger_background_sync() is None


class TestAuthLockedUnlockFlow:
    @pytest.mark.asyncio
    async def test_locked_startup_wrong_password_unlock_persists_and_starts_services(
        self, in_memory_db, tmp_path, monkeypatch
    ):
        main_db = in_memory_db["main_db"]
        monkeypatch.chdir(tmp_path)
        state = _make_state()
        state.db_encryption_password = "stale-pass"
        auth = AuthService(state)
        fake_managers = [_FakeDbManager(state, "correct-pass") for _ in range(3)]
        state.metadata_manager, state.share_metadata_manager, state.forward_metadata_manager = fake_managers

        fake_client = MagicMock()
        fake_client.is_connected = MagicMock(return_value=True)
        discovered_groups = [(1, -1001, "TDrive")]
        with (
            patch("core_app.core.utils.ensure_client_connected", AsyncMock(return_value=fake_client)),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.get_all_tdrive_groups",
                AsyncMock(return_value=discovered_groups),
            ),
            patch("core_app.infrastructure.telegram.telegram_comms._ensure_permanently_muted", AsyncMock()),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.get_group_message_count",
                AsyncMock(return_value=42),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.get_or_create_relay_channel",
                AsyncMock(return_value=None),
            ),
            patch(
                "core_app.infrastructure.telegram.telegram_comms.get_or_export_channel_invite",
                AsyncMock(return_value=None),
            ),
        ):
            res = await auth.initialize_drive()

        assert res == {"success": True, "db_locked": True}
        assert state.db_locked is True
        assert state.db_encryption_password is None
        assert state.db_unlock_pending_groups == discovered_groups
        # Locked startup must not write discovered groups into an empty/un-unlocked DB.
        row = main_db._get_conn().execute("SELECT COUNT(*) FROM storage_groups").fetchone()
        assert row[0] == 0

        harness = _SystemHarness(auth, state, fake_managers[0], fake_managers[1], fake_managers[2])
        assert harness.get_db_encryption_status() == {"success": True, "enabled": False, "locked": True}

        with patch("core_app.core.utils.ensure_client_connected", AsyncMock(return_value=fake_client)):
            wrong = await harness.unlock_db_encryption("wrong-pass")
            assert wrong == {"success": False, "error_code": ErrorCode.DB_PASSWORD_INVALID}
            assert state.db_locked is True
            assert state.db_encryption_password is None
            assert harness.background_started == 0
            assert not (tmp_path / "file" / "user_data" / "info.json").exists()

            good = await harness.unlock_db_encryption("correct-pass")
            assert good == {"success": True}

        assert state.db_locked is False
        assert state.db_encryption_password == "correct-pass"
        assert state.db_unlock_pending_groups == []
        assert harness.background_started == 1
        assert harness.get_db_encryption_status() == {"success": True, "enabled": True, "locked": False}
        row = (
            main_db._get_conn()
            .execute("SELECT group_index, telegram_group_id, msg_count FROM storage_groups")
            .fetchone()
        )
        assert tuple(row) == (1, -1001, 42)

        info_path = tmp_path / "file" / "user_data" / "info.json"
        raw_info = info_path.read_text(encoding="utf-8")
        assert "correct-pass" not in raw_info
        assert json.loads(raw_info)["api_id"] == 123456
        assert auth._get_saved_credentials_full() == (123456, "hash", "correct-pass")
        assert auth._get_saved_api_credentials() == (123456, "hash")
        assert auth._last_saved_db_password == "correct-pass"


class TestUpdateDbEncryptionPassword:
    @pytest.mark.asyncio
    async def test_enable_change_disable_purge_old_bases_and_persist(self, in_memory_db, tmp_path, monkeypatch):
        db = in_memory_db["main_db"]
        monkeypatch.chdir(tmp_path)
        state = _make_state()
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()
        state.client = client
        state.metadata_manager = mgr
        share_mgr = MagicMock()
        share_mgr._base_msg_ref = (-1001, 77)
        share_mgr.DB_LABEL = "ShareDB"
        share_mgr.sync_db_to_cloud = AsyncMock(return_value=True)
        state.share_metadata_manager = share_mgr
        state.forward_metadata_manager = None
        auth = AuthService(state)
        harness = _SystemHarness(auth, state, mgr, share_mgr, None)

        FolderRepository(db).add_folder(1, "BeforeA")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        base_default_id = mgr._last_snapshot_msg_id
        FolderRepository(db).add_folder(1, "BeforeB")
        assert await mgr.sync_db_to_cloud(client, -1001, 123456) is True
        delta_default_id = mgr._last_snapshot_msg_id
        assert base_default_id != delta_default_id

        # Enable custom password
        res = await harness.update_db_encryption_password(True, "pass-one", "")
        assert res == {"success": True, "enabled": True}
        assert state.db_encryption_password == "pass-one"
        assert mgr._prev_base_msg_ref is None
        msgs = store.messages[-1001]
        assert len(msgs) == 1
        base_pass1 = msgs[0]
        assert base_pass1.id not in (base_default_id, delta_default_id)
        assert base_pass1.text.endswith(" p=1")
        deleted_ids = {mid for _gid, ids in store.deleted for mid in ids}
        assert {base_default_id, delta_default_id}.issubset(deleted_ids)
        header, _raw = decode_base_envelope(
            cr.decrypt(await base_pass1.download_media(file=bytes), cr.generate_cloud_db_key("123456", "pass-one"))
        )
        assert header.flags == FLAG_CUSTOM_PASSWORD
        share_mgr.sync_db_to_cloud.assert_awaited_once()
        assert share_mgr.sync_db_to_cloud.await_args.kwargs == {"force_base": True, "purge_old_bases": True}
        info_path = tmp_path / "file" / "user_data" / "info.json"
        assert "pass-one" not in info_path.read_text(encoding="utf-8")
        assert auth._get_saved_credentials_full() == (123456, "hash", "pass-one")

        # Wrong current password and too-short new password fail fast without upload or state mutation.
        send_count = client.send_file.await_count
        bad_current = await harness.update_db_encryption_password(True, "pass-two", "wrong-current")
        assert bad_current == {"success": False, "error_code": ErrorCode.DB_PASSWORD_INVALID}
        too_short = await harness.update_db_encryption_password(True, "short", "pass-one")
        assert too_short == {"success": False, "error_code": ErrorCode.DB_PASSWORD_TOO_SHORT}
        assert state.db_encryption_password == "pass-one"
        assert client.send_file.await_count == send_count

        # Change custom password
        res = await harness.update_db_encryption_password(True, "pass-two", "pass-one")
        assert res == {"success": True, "enabled": True}
        assert state.db_encryption_password == "pass-two"
        msgs = store.messages[-1001]
        assert len(msgs) == 1
        base_pass2 = msgs[0]
        assert base_pass2.id != base_pass1.id
        assert base_pass2.text.endswith(" p=1")
        header, _raw = decode_base_envelope(
            cr.decrypt(await base_pass2.download_media(file=bytes), cr.generate_cloud_db_key("123456", "pass-two"))
        )
        assert header.flags == FLAG_CUSTOM_PASSWORD
        deleted_ids = {mid for _gid, ids in store.deleted for mid in ids}
        assert base_pass1.id in deleted_ids
        assert auth._get_saved_credentials_full()[2] == "pass-two"
        assert share_mgr.sync_db_to_cloud.await_count == 2

        # Disable custom password
        res = await harness.update_db_encryption_password(False, "", "pass-two")
        assert res == {"success": True, "enabled": False}
        assert state.db_encryption_password is None
        msgs = store.messages[-1001]
        assert len(msgs) == 1
        base_disabled = msgs[0]
        assert base_disabled.id != base_pass2.id
        assert " p=1" not in base_disabled.text
        header, _raw = decode_base_envelope(
            cr.decrypt(await base_disabled.download_media(file=bytes), cr.generate_key_from_api_id("123456"))
        )
        assert header.flags == 0
        deleted_ids = {mid for _gid, ids in store.deleted for mid in ids}
        assert base_pass2.id in deleted_ids
        assert auth._get_saved_credentials_full() == (123456, "hash", None)
        raw_info = info_path.read_text(encoding="utf-8")
        assert "pass-two" not in raw_info
        assert share_mgr.sync_db_to_cloud.await_count == 3

        # Disabling when already disabled is a no-op.
        send_count = client.send_file.await_count
        noop = await harness.update_db_encryption_password(False, "", "")
        assert noop == {"success": True, "enabled": False}
        assert client.send_file.await_count == send_count

    @pytest.mark.asyncio
    async def test_upload_failure_rolls_back_password_and_preserves_info(self, in_memory_db, tmp_path, monkeypatch):
        db = in_memory_db["main_db"]
        monkeypatch.chdir(tmp_path)
        state = _make_state()
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()
        state.client = client
        state.metadata_manager = mgr
        auth = AuthService(state)
        harness = _SystemHarness(auth, state, mgr)

        FolderRepository(db).add_folder(1, "Keep")
        enabled = await harness.update_db_encryption_password(True, "keep-pass", "")
        assert enabled == {"success": True, "enabled": True}
        info_path = tmp_path / "file" / "user_data" / "info.json"
        info_before = Path(info_path).read_bytes()
        messages_before = list(store.messages[-1001])
        send_count = client.send_file.await_count

        FolderRepository(db).add_folder(1, "WillFail")
        store.fail_next_send = True
        failed = await harness.update_db_encryption_password(True, "next-pass", "keep-pass")
        assert failed == {"success": False, "error_code": ErrorCode.INTERNAL_ERROR}
        assert state.db_encryption_password == "keep-pass"
        assert client.send_file.await_count == send_count + 1
        assert store.messages[-1001] == messages_before
        assert Path(info_path).read_bytes() == info_before
        assert auth._get_saved_credentials_full()[2] == "keep-pass"

    @pytest.mark.asyncio
    async def test_purge_old_bases_cleans_known_legacy_snapshots_across_rotated_groups(self, in_memory_db):
        db = in_memory_db["main_db"]
        state = _make_state(group_id=-1002)
        state.group_id_map = {1: -1001, 2: -1002}
        mgr = MetadataManager(db, state)
        store = _FakeTelegramStore()
        client = store.build_client()

        raw_sqlite = db._get_conn().serialize(name="main")
        legacy_enc = cr.encrypt(
            encode_base_envelope(raw_sqlite, epoch_id=0x1111, seq=0),
            cr.generate_cloud_db_key("123456", None),
        )
        old_group_legacy = store._make_msg(
            -1001,
            20,
            format_snapshot_caption(MetadataManager.SNAPSHOT_TAG, kind=KIND_BASE, epoch_id=0x1111, seq=0),
            legacy_enc,
            20.0,
        )
        old_group_orphan = store._make_msg(-1001, 10, MetadataManager.SNAPSHOT_TAG, legacy_enc, 10.0)
        old_group_race_newer = store._make_msg(
            -1001,
            30,
            format_snapshot_caption(
                MetadataManager.SNAPSHOT_TAG, kind=KIND_BASE, epoch_id=0x2222, seq=0, password_protected=True
            ),
            legacy_enc,
            30.0,
        )
        store.messages[-1001] = [old_group_orphan, old_group_legacy]

        assert await mgr.initialize_db(client, group_id=[-1001, -1002], api_id=123456) is True
        # Inject a newer message written on another device after initialization; purge must keep it.
        store.messages[-1001].append(old_group_race_newer)

        state.db_encryption_password = "rotated-pass"
        assert await mgr.sync_db_to_cloud(client, -1002, 123456, force_base=True, purge_old_bases=True) is True

        remaining_old_group_ids = [m.id for m in store.messages[-1001]]
        assert remaining_old_group_ids == [30]
        assert len(store.messages[-1002]) == 1
        assert store.messages[-1002][0].text.endswith(" p=1")


class TestLogoutClearsDbPassword:
    @pytest.mark.asyncio
    async def test_perform_logout_clears_runtime_fields_and_removes_info_json(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        state = SharedState()
        state.api_id = 123456
        state.api_hash = "hash"
        state.db_encryption_password = "logout-pass"
        state.db_locked = True
        state.db_unlock_pending_groups = [(1, -1001, "TDrive")]
        state.client = None
        state.clients_pool = []
        auth = AuthService(state)
        assert auth.save_db_encryption_password("logout-pass") is True
        info_path = tmp_path / "file" / "user_data" / "info.json"
        assert info_path.exists()
        assert "logout-pass" not in info_path.read_text(encoding="utf-8")

        # The suite protects ./file/user_data by redirecting rmtree; allow deleting the tmp copy here.
        def _tmp_rmtree(path, *args, **kwargs):
            target = Path(path)
            assert target.resolve() == (tmp_path / "file" / "user_data").resolve()
            for child in sorted(target.rglob("*"), reverse=True):
                if child.is_dir():
                    child.rmdir()
                else:
                    child.unlink()
            target.rmdir()

        import shutil

        monkeypatch.setattr(shutil, "rmtree", _tmp_rmtree)
        res = await auth.perform_logout()
        assert res == {"success": True}
        assert state.db_encryption_password is None
        assert state.db_locked is False
        assert state.db_unlock_pending_groups == []
        assert not info_path.exists()
        assert auth._get_saved_credentials_full() == (None, None, None)


def test_shared_state_defaults_to_unlocked_without_password():
    state = SharedState()
    assert state.db_encryption_password is None
    assert state.db_locked is False
    assert state.db_unlock_pending_groups == []
