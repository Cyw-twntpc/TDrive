"""Unit tests for legacy video 512 KB sub-block background backfill migration."""

import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telethon.errors import FloodWaitError

from core_app.core import crypto_handler as cr
from core_app.core import utils
from core_app.core.app_info import APP_VERSION
from core_app.infrastructure.database.main_db.database import FOLDER_TYPE_SHARED_ROOT
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.migrations.video_subblock_compat import (
    FILE_FORMAT_MIGRATION_RULES,
    FileFormatRule,
    SUBBLOCK_BACKFILL_VERSION,
    SUBBLOCK_FORMAT_VERSION,
    _query_legacy_video_subblock_candidates,
    _read_current_map_msg_id,
    backfill_legacy_video_subblocks,
    upgrade_single_legacy_video_subblocks,
)


def _make_box(box_type: bytes, payload: bytes) -> bytes:
    """Build a minimal ISO BMFF box."""
    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def _make_faststart_bytes() -> bytes:
    return (
        _make_box(b"ftyp", b"isom\x00\x00\x00\x00isom") + _make_box(b"moov", b"m" * 32) + _make_box(b"mdat", b"d" * 64)
    )


def _make_non_faststart_bytes() -> bytes:
    return (
        _make_box(b"ftyp", b"isom\x00\x00\x00\x00isom") + _make_box(b"mdat", b"d" * 64) + _make_box(b"moov", b"m" * 32)
    )


def _make_shared_state(group_id: int = -100123456):
    client = MagicMock()
    client.is_connected.return_value = True
    state = SimpleNamespace(
        client=client,
        clients_pool=[],
        api_id=12345,
        group_id=group_id,
        active_group_index=1,
        group_id_map={1: group_id},
        current_group_msg_count=0,
        bot_cooldown_until={},
        realtime_demand_controller=None,
        get_telegram_group_id=lambda idx: group_id if idx == 1 else group_id,
    )
    return state


def _insert_file(
    main_db, folder_id: int, name: str, file_hash: str, map_msg_id: int, *, size: int = 1024, forward_key=None
):
    repo = FileRepository(main_db)
    fid, mid = repo.add_file(
        folder_id,
        name,
        1700000000.0,
        file_hash=file_hash,
        size=float(size),
        forward_key=forward_key,
    )
    repo.update_file_map_msg_id(fid, map_msg_id)
    return fid, mid


class TestUpgradeSingleLegacyVideoSubblocks:
    @pytest.mark.asyncio
    async def test_faststart_mp4_upgrades_only_part_1(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        file_hash = "a" * 64
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        old_map_id = utils.encode_global_msg_id(1, 900)
        p1_old = utils.encode_global_msg_id(1, 101)
        p2_old = utils.encode_global_msg_id(1, 102)
        p3_old = utils.encode_global_msg_id(1, 103)
        fid, _ = _insert_file(main_db, 1, "fast.mp4", file_hash, old_map_id, size=20 * 1024 * 1024)

        plain_p1 = _make_faststart_bytes()
        enc_p1 = cr.encrypt(plain_p1, key)
        new_p1 = utils.encode_global_msg_id(1, 201)
        new_map_id = utils.encode_global_msg_id(1, 901)

        metadata_manager = MagicMock()
        metadata_manager._map_cache = {old_map_id: {"stale": True}}
        metadata_manager.fetch_map_file = AsyncMock(
            return_value={
                str(fid): {
                    "c": [[1, p1_old, "h1"], [2, p2_old, "h2"], [3, p3_old, "h3"]],
                    "m": {},
                }
            }
        )
        metadata_manager.save_map_file = AsyncMock(return_value=new_map_id)
        metadata_manager.sync_db_to_cloud = AsyncMock(return_value=True)

        stream_buffer = MagicMock()
        preview_cache = MagicMock()
        preview_cache.put_chunk = MagicMock(return_value=True)

        downloaded_ids = []

        async def _fake_dl(_state, gmid):
            downloaded_ids.append(gmid)
            return enc_p1

        uploaded_parts = []

        async def _fake_ul(_state, _gid, part_num, enc_bytes):
            uploaded_parts.append((part_num, enc_bytes))
            return new_p1, "new_h1"

        deleted_ids = []

        async def _fake_del(_client, _state, gmids):
            deleted_ids.extend(gmids)
            return len(gmids)

        with (
            patch("core_app.migrations.video_subblock_compat._download_raw_chunk_for_backfill", side_effect=_fake_dl),
            patch(
                "core_app.migrations.video_subblock_compat._upload_subblocked_chunk_for_backfill", side_effect=_fake_ul
            ),
            patch(
                "core_app.migrations.video_subblock_compat._delete_cloud_messages_best_effort", side_effect=_fake_del
            ),
            patch(
                "core_app.migrations.video_subblock_compat.telegram_comms.check_and_rotate_group_if_needed",
                new_callable=AsyncMock,
            ),
        ):
            outcome = await upgrade_single_legacy_video_subblocks(
                {"file_id": fid, "name": "fast.mp4", "hash": file_hash, "map_msg_id": old_map_id},
                main_db,
                metadata_manager,
                state,
                stream_buffer=stream_buffer,
                preview_cache=preview_cache,
            )

        assert outcome == "upgraded"
        assert downloaded_ids == [p1_old]
        assert len(uploaded_parts) == 1
        assert uploaded_parts[0][0] == 1
        assert cr.is_subblocked_payload(uploaded_parts[0][1])

        saved_payload = metadata_manager.save_map_file.call_args.args[3]
        entry = saved_payload[str(fid)]
        assert entry["c"] == [[1, new_p1, "new_h1"], [2, p2_old, "h2"], [3, p3_old, "h3"]]
        assert "sb_v" not in entry["m"]
        assert entry["m"]["sb_parts"] == [1]
        assert entry["m"]["moov"] == "faststart"

        assert _read_current_map_msg_id(main_db, fid) == new_map_id
        with main_db.locked_connection() as conn:
            ver_row = conn.execute("SELECT format_ver FROM files WHERE id = ?", (fid,)).fetchone()
        assert ver_row["format_ver"] == APP_VERSION
        metadata_manager.sync_db_to_cloud.assert_awaited_once()
        assert old_map_id not in metadata_manager._map_cache
        stream_buffer.invalidate_file.assert_called_once_with(fid)
        preview_cache.put_chunk.assert_called_once()
        assert set(deleted_ids) == {p1_old, old_map_id}

    @pytest.mark.asyncio
    async def test_non_faststart_multichunk_mp4_upgrades_part_1_and_tail(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        file_hash = "b" * 64
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        old_map_id = utils.encode_global_msg_id(1, 910)
        p1_old = utils.encode_global_msg_id(1, 111)
        p2_old = utils.encode_global_msg_id(1, 112)
        p3_old = utils.encode_global_msg_id(1, 113)
        fid, _ = _insert_file(main_db, 1, "tail.mp4", file_hash, old_map_id, size=24 * 1024 * 1024)

        enc_p1 = cr.encrypt(_make_non_faststart_bytes(), key)
        enc_p3 = cr.encrypt(b"tail-payload" * 16, key)
        new_p1 = utils.encode_global_msg_id(1, 211)
        new_p3 = utils.encode_global_msg_id(1, 213)
        new_map_id = utils.encode_global_msg_id(1, 911)

        metadata_manager = MagicMock()
        metadata_manager._map_cache = {}
        metadata_manager.fetch_map_file = AsyncMock(
            return_value={
                str(fid): {
                    "c": [[1, p1_old, "h1"], [2, p2_old, "h2"], [3, p3_old, "h3"]],
                    "m": {},
                }
            }
        )
        metadata_manager.save_map_file = AsyncMock(return_value=new_map_id)
        metadata_manager.sync_db_to_cloud = AsyncMock(return_value=True)

        raw_map = {p1_old: enc_p1, p3_old: enc_p3}
        ul_map = {1: (new_p1, "new_h1"), 3: (new_p3, "new_h3")}
        deleted_ids = []

        async def _fake_dl(_state, gmid):
            return raw_map.get(gmid)

        async def _fake_ul(_state, _gid, part_num, enc_bytes):
            assert cr.is_subblocked_payload(enc_bytes)
            return ul_map[part_num]

        async def _fake_del(_client, _state, gmids):
            deleted_ids.extend(gmids)
            return len(gmids)

        with (
            patch("core_app.migrations.video_subblock_compat._download_raw_chunk_for_backfill", side_effect=_fake_dl),
            patch(
                "core_app.migrations.video_subblock_compat._upload_subblocked_chunk_for_backfill", side_effect=_fake_ul
            ),
            patch(
                "core_app.migrations.video_subblock_compat._delete_cloud_messages_best_effort", side_effect=_fake_del
            ),
            patch(
                "core_app.migrations.video_subblock_compat.telegram_comms.check_and_rotate_group_if_needed",
                new_callable=AsyncMock,
            ),
        ):
            outcome = await upgrade_single_legacy_video_subblocks(
                {"file_id": fid, "name": "tail.mp4", "hash": file_hash, "map_msg_id": old_map_id},
                main_db,
                metadata_manager,
                state,
            )

        assert outcome == "upgraded"
        entry = metadata_manager.save_map_file.call_args.args[3][str(fid)]
        assert entry["c"] == [[1, new_p1, "new_h1"], [2, p2_old, "h2"], [3, new_p3, "new_h3"]]
        assert entry["m"]["sb_parts"] == [1, 3]
        assert entry["m"]["moov"] == "moov_after_mdat"
        assert set(deleted_ids) == {p1_old, p3_old, old_map_id}

    @pytest.mark.asyncio
    async def test_single_chunk_non_faststart_mp4_upgrades_part_1_once(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        file_hash = "c" * 64
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        old_map_id = utils.encode_global_msg_id(1, 920)
        p1_old = utils.encode_global_msg_id(1, 121)
        fid, _ = _insert_file(main_db, 1, "single.mp4", file_hash, old_map_id, size=1024)

        enc_p1 = cr.encrypt(_make_non_faststart_bytes(), key)
        new_p1 = utils.encode_global_msg_id(1, 221)
        new_map_id = utils.encode_global_msg_id(1, 921)

        metadata_manager = MagicMock()
        metadata_manager._map_cache = {}
        metadata_manager.fetch_map_file = AsyncMock(return_value={str(fid): {"c": [[1, p1_old, "h1"]], "m": {}}})
        metadata_manager.save_map_file = AsyncMock(return_value=new_map_id)
        metadata_manager.sync_db_to_cloud = AsyncMock(return_value=True)

        dl_mock = AsyncMock(return_value=enc_p1)
        ul_mock = AsyncMock(return_value=(new_p1, "new_h1"))

        with (
            patch("core_app.migrations.video_subblock_compat._download_raw_chunk_for_backfill", dl_mock),
            patch("core_app.migrations.video_subblock_compat._upload_subblocked_chunk_for_backfill", ul_mock),
            patch(
                "core_app.migrations.video_subblock_compat._delete_cloud_messages_best_effort", new_callable=AsyncMock
            ),
            patch(
                "core_app.migrations.video_subblock_compat.telegram_comms.check_and_rotate_group_if_needed",
                new_callable=AsyncMock,
            ),
        ):
            outcome = await upgrade_single_legacy_video_subblocks(
                {"file_id": fid, "name": "single.mp4", "hash": file_hash, "map_msg_id": old_map_id},
                main_db,
                metadata_manager,
                state,
            )

        assert outcome == "upgraded"
        assert dl_mock.await_count == 1
        assert ul_mock.await_count == 1
        entry = metadata_manager.save_map_file.call_args.args[3][str(fid)]
        assert entry["m"]["sb_parts"] == [1]
        assert entry["m"]["moov"] == "moov_after_mdat"

    @pytest.mark.asyncio
    async def test_non_mp4_mkv_upgrades_part_1_and_marks_non_mp4(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        file_hash = "d" * 64
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        old_map_id = utils.encode_global_msg_id(1, 930)
        p1_old = utils.encode_global_msg_id(1, 131)
        p2_old = utils.encode_global_msg_id(1, 132)
        fid, _ = _insert_file(main_db, 1, "movie.mkv", file_hash, old_map_id, size=12 * 1024 * 1024)

        enc_p1 = cr.encrypt(b"\x1a\x45\xdf\xa3" + b"x" * 128, key)
        new_p1 = utils.encode_global_msg_id(1, 231)
        new_map_id = utils.encode_global_msg_id(1, 931)

        metadata_manager = MagicMock()
        metadata_manager._map_cache = {}
        metadata_manager.fetch_map_file = AsyncMock(
            return_value={str(fid): {"c": [[1, p1_old, "h1"], [2, p2_old, "h2"]], "m": {}}}
        )
        metadata_manager.save_map_file = AsyncMock(return_value=new_map_id)
        metadata_manager.sync_db_to_cloud = AsyncMock(return_value=True)

        dl_mock = AsyncMock(return_value=enc_p1)
        ul_mock = AsyncMock(return_value=(new_p1, "new_h1"))

        with (
            patch("core_app.migrations.video_subblock_compat._download_raw_chunk_for_backfill", dl_mock),
            patch("core_app.migrations.video_subblock_compat._upload_subblocked_chunk_for_backfill", ul_mock),
            patch(
                "core_app.migrations.video_subblock_compat._delete_cloud_messages_best_effort", new_callable=AsyncMock
            ),
            patch(
                "core_app.migrations.video_subblock_compat.telegram_comms.check_and_rotate_group_if_needed",
                new_callable=AsyncMock,
            ),
        ):
            outcome = await upgrade_single_legacy_video_subblocks(
                {"file_id": fid, "name": "movie.mkv", "hash": file_hash, "map_msg_id": old_map_id},
                main_db,
                metadata_manager,
                state,
            )

        assert outcome == "upgraded"
        assert dl_mock.await_count == 1
        entry = metadata_manager.save_map_file.call_args.args[3][str(fid)]
        assert entry["m"]["sb_parts"] == [1]
        assert entry["m"]["moov"] == "non_mp4"

    @pytest.mark.asyncio
    async def test_idempotent_fast_skip_when_sb_v_matches(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        file_hash = "e" * 64
        old_map_id = utils.encode_global_msg_id(1, 940)
        fid, _ = _insert_file(main_db, 1, "done.mp4", file_hash, old_map_id)

        metadata_manager = MagicMock()
        metadata_manager.save_map_file = AsyncMock()
        metadata_manager.fetch_map_file = AsyncMock(
            return_value={
                str(fid): {
                    "c": [[1, utils.encode_global_msg_id(1, 141), "h1"]],
                    "m": {"sb_v": SUBBLOCK_BACKFILL_VERSION, "sb_parts": [1], "moov": "faststart"},
                }
            }
        )
        dl_mock = AsyncMock()
        with patch("core_app.migrations.video_subblock_compat._download_raw_chunk_for_backfill", dl_mock):
            outcome = await upgrade_single_legacy_video_subblocks(
                {"file_id": fid, "name": "done.mp4", "hash": file_hash, "map_msg_id": old_map_id},
                main_db,
                metadata_manager,
                state,
            )

        assert outcome == "already_upgraded"
        dl_mock.assert_not_awaited()
        metadata_manager.save_map_file.assert_not_awaited()
        with main_db.locked_connection() as conn:
            ver_row = conn.execute("SELECT format_ver FROM files WHERE id = ?", (fid,)).fetchone()
        assert ver_row["format_ver"] == APP_VERSION

    @pytest.mark.asyncio
    async def test_optimistic_concurrency_guard_rolls_back_on_map_change(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        file_hash = "f" * 64
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        old_map_id = utils.encode_global_msg_id(1, 950)
        concurrent_map_id = utils.encode_global_msg_id(1, 959)
        p1_old = utils.encode_global_msg_id(1, 151)
        new_p1 = utils.encode_global_msg_id(1, 251)
        new_map_id = utils.encode_global_msg_id(1, 951)
        fid, _ = _insert_file(main_db, 1, "race.mp4", file_hash, old_map_id)

        enc_p1 = cr.encrypt(_make_faststart_bytes(), key)
        metadata_manager = MagicMock()
        metadata_manager._map_cache = {}
        metadata_manager.fetch_map_file = AsyncMock(return_value={str(fid): {"c": [[1, p1_old, "h1"]], "m": {}}})

        async def _save_and_race(*_args, **_kwargs):
            FileRepository(main_db).update_file_map_msg_id(fid, concurrent_map_id)
            return new_map_id

        metadata_manager.save_map_file = AsyncMock(side_effect=_save_and_race)
        deleted_ids = []

        async def _fake_del(_client, _state, gmids):
            deleted_ids.extend(gmids)
            return len(gmids)

        with (
            patch(
                "core_app.migrations.video_subblock_compat._download_raw_chunk_for_backfill",
                AsyncMock(return_value=enc_p1),
            ),
            patch(
                "core_app.migrations.video_subblock_compat._upload_subblocked_chunk_for_backfill",
                AsyncMock(return_value=(new_p1, "new_h1")),
            ),
            patch(
                "core_app.migrations.video_subblock_compat._delete_cloud_messages_best_effort", side_effect=_fake_del
            ),
            patch(
                "core_app.migrations.video_subblock_compat.telegram_comms.check_and_rotate_group_if_needed",
                new_callable=AsyncMock,
            ),
        ):
            outcome = await upgrade_single_legacy_video_subblocks(
                {"file_id": fid, "name": "race.mp4", "hash": file_hash, "map_msg_id": old_map_id},
                main_db,
                metadata_manager,
                state,
            )

        assert outcome == "skipped"
        assert set(deleted_ids) == {new_p1, new_map_id}
        assert _read_current_map_msg_id(main_db, fid) == concurrent_map_id

    @pytest.mark.asyncio
    async def test_orphan_rollback_on_mid_upgrade_upload_failure(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        file_hash = "1" * 64
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        old_map_id = utils.encode_global_msg_id(1, 960)
        p1_old = utils.encode_global_msg_id(1, 161)
        p2_old = utils.encode_global_msg_id(1, 162)
        new_p1 = utils.encode_global_msg_id(1, 261)
        fid, _ = _insert_file(main_db, 1, "fail_tail.mp4", file_hash, old_map_id, size=16 * 1024 * 1024)

        enc_p1 = cr.encrypt(_make_non_faststart_bytes(), key)
        enc_p2 = cr.encrypt(b"tail", key)
        metadata_manager = MagicMock()
        metadata_manager.fetch_map_file = AsyncMock(
            return_value={str(fid): {"c": [[1, p1_old, "h1"], [2, p2_old, "h2"]], "m": {}}}
        )
        deleted_ids = []

        async def _fake_dl(_state, gmid):
            return enc_p1 if gmid == p1_old else enc_p2

        async def _fake_ul(_state, _gid, part_num, _enc_bytes):
            if part_num == 1:
                return new_p1, "new_h1"
            raise RuntimeError("boom on tail upload")

        async def _fake_del(_client, _state, gmids):
            deleted_ids.extend(gmids)
            return len(gmids)

        with (
            patch("core_app.migrations.video_subblock_compat._download_raw_chunk_for_backfill", side_effect=_fake_dl),
            patch(
                "core_app.migrations.video_subblock_compat._upload_subblocked_chunk_for_backfill", side_effect=_fake_ul
            ),
            patch(
                "core_app.migrations.video_subblock_compat._delete_cloud_messages_best_effort", side_effect=_fake_del
            ),
        ):
            with pytest.raises(RuntimeError, match="boom on tail upload"):
                await upgrade_single_legacy_video_subblocks(
                    {"file_id": fid, "name": "fail_tail.mp4", "hash": file_hash, "map_msg_id": old_map_id},
                    main_db,
                    metadata_manager,
                    state,
                )

        assert deleted_ids == [new_p1]
        assert _read_current_map_msg_id(main_db, fid) == old_map_id

    @pytest.mark.asyncio
    async def test_real_preview_cache_preserves_and_upgrades_cached_tail_chunk(self, in_memory_db, tmp_path):
        from core_app.application.file_system.preview_cache_manager import PreviewCacheManager

        main_db = in_memory_db.main_db
        state = _make_shared_state()
        file_hash = "a1" * 32
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        old_map_id = utils.encode_global_msg_id(1, 970)
        p1_old = utils.encode_global_msg_id(1, 171)
        p2_old = utils.encode_global_msg_id(1, 172)
        fid, _ = _insert_file(main_db, 1, "cached_tail.mp4", file_hash, old_map_id, size=16 * 1024 * 1024)

        plain_p1 = _make_non_faststart_bytes()
        plain_p2 = b"tail-cache-data" * 32
        enc_p1 = cr.encrypt(plain_p1, key)
        enc_p2 = cr.encrypt(plain_p2, key)
        new_p1 = utils.encode_global_msg_id(1, 271)
        new_p2 = utils.encode_global_msg_id(1, 272)
        new_map_id = utils.encode_global_msg_id(1, 971)

        preview_cache = PreviewCacheManager(db_path=str(tmp_path / "local_previews.db"))
        try:
            assert preview_cache.put_chunk(fid, 1, enc_p2, "video_chunk", file_hash, len(plain_p2)) is True
            metadata_manager = MagicMock()
            metadata_manager._map_cache = {}
            metadata_manager.fetch_map_file = AsyncMock(
                return_value={str(fid): {"c": [[1, p1_old, "h1"], [2, p2_old, "h2"]], "m": {}}}
            )
            metadata_manager.save_map_file = AsyncMock(return_value=new_map_id)
            metadata_manager.sync_db_to_cloud = AsyncMock(return_value=True)

            raw_map = {p1_old: enc_p1, p2_old: enc_p2}
            ul_map = {1: (new_p1, "new_h1"), 2: (new_p2, "new_h2")}

            async def _fake_dl(_state, gmid):
                return raw_map.get(gmid)

            async def _fake_ul(_state, _gid, part_num, _enc_bytes):
                return ul_map[part_num]

            with (
                patch(
                    "core_app.migrations.video_subblock_compat._download_raw_chunk_for_backfill", side_effect=_fake_dl
                ),
                patch(
                    "core_app.migrations.video_subblock_compat._upload_subblocked_chunk_for_backfill",
                    side_effect=_fake_ul,
                ),
                patch(
                    "core_app.migrations.video_subblock_compat._delete_cloud_messages_best_effort",
                    new_callable=AsyncMock,
                ),
                patch(
                    "core_app.migrations.video_subblock_compat.telegram_comms.check_and_rotate_group_if_needed",
                    new_callable=AsyncMock,
                ),
            ):
                outcome = await upgrade_single_legacy_video_subblocks(
                    {"file_id": fid, "name": "cached_tail.mp4", "hash": file_hash, "map_msg_id": old_map_id},
                    main_db,
                    metadata_manager,
                    state,
                    preview_cache=preview_cache,
                    active_video_content_id=fid,
                )

            assert outcome == "upgraded"
            # Both head (chunk 0) and previously cached tail (chunk 1) must be readable as sub-blocked slices.
            assert preview_cache.get_chunk_slice(fid, 0, file_hash, 0, 0) == plain_p1
            assert preview_cache.get_chunk_slice(fid, 1, file_hash, 0, 0) == plain_p2
        finally:
            preview_cache.close()


class TestCandidateFilteringAndBackfillLoop:
    def test_query_excludes_trashed_shared_forwarded_and_non_videos(self, in_memory_db):
        main_db = in_memory_db.main_db
        with main_db.transaction() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO folders (name, parent_id, folder_type) VALUES (?, ?, ?)",
                ("SharedZone", 1, FOLDER_TYPE_SHARED_ROOT),
            )
            shared_folder_id = cur.lastrowid
            cur.execute(
                "INSERT INTO folders (name, parent_id, folder_type) VALUES (?, ?, ?)",
                ("Recycle Bin", 1, 0),
            )
            recycle_id = cur.lastrowid

        fid_ok, _ = _insert_file(main_db, 1, "eligible.mp4", "2" * 64, utils.encode_global_msg_id(1, 301))
        _insert_file(main_db, 1, "document.pdf", "3" * 64, utils.encode_global_msg_id(1, 302))
        _insert_file(main_db, 1, "forwarded.mp4", "4" * 64, utils.encode_global_msg_id(1, 303), forward_key="fwd-1")
        _insert_file(main_db, shared_folder_id, "shared.mp4", "5" * 64, utils.encode_global_msg_id(1, 304))
        _insert_file(main_db, recycle_id, "bin.mp4", "6" * 64, utils.encode_global_msg_id(1, 305))
        _fid_trashed, mid_trashed = _insert_file(
            main_db, 1, "trashed.mp4", "7" * 64, utils.encode_global_msg_id(1, 306)
        )
        with main_db.transaction() as conn:
            conn.execute(
                "INSERT INTO trash_metadata (item_id, item_type, original_parent_id, original_name, trashed_date) "
                "VALUES (?, 'file', 1, 'trashed.mp4', 1700000000.0)",
                (mid_trashed,),
            )

        candidates = _query_legacy_video_subblock_candidates(main_db)
        assert [c["file_id"] for c in candidates] == [fid_ok]

    @pytest.mark.asyncio
    async def test_backfill_yields_while_busy_and_stops_on_long_flood_wait(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        fid1, _ = _insert_file(main_db, 1, "one.mp4", "8" * 64, utils.encode_global_msg_id(1, 401))
        fid2, _ = _insert_file(main_db, 1, "two.mp4", "9" * 64, utils.encode_global_msg_id(1, 402))

        busy_checks = [True, False]

        def _has_active():
            return busy_checks.pop(0) if busy_checks else False

        service = SimpleNamespace(
            _closed=False,
            _is_closing=False,
            _shared_state=state,
            db_handler=main_db,
            metadata_manager=MagicMock(),
            buffer=None,
            preview_cache=None,
            _active_video_content_id=None,
            _transfer_service=SimpleNamespace(has_active_transfers=_has_active, _is_closing=False),
        )

        called_ids = []

        async def _fake_upgrade(row, *_args, **_kwargs):
            called_ids.append(int(row["file_id"]))
            err = FloodWaitError(request=None, capture=120)
            raise err

        with (
            patch(
                "core_app.migrations.video_subblock_compat.upgrade_single_legacy_video_subblocks",
                side_effect=_fake_upgrade,
            ),
            patch("core_app.migrations.video_subblock_compat.asyncio.sleep", new_callable=AsyncMock) as sleep_mock,
        ):
            stats = await backfill_legacy_video_subblocks(
                service,
                busy_poll_seconds=0.05,
                inter_item_delay_seconds=0.0,
                max_flood_wait_sleep_seconds=30.0,
            )

        assert stats["scanned"] == 2
        assert called_ids == [fid1]
        assert fid2 not in called_ids
        sleep_mock.assert_awaited()

    @pytest.mark.asyncio
    async def test_backfill_yields_while_video_playing(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        _insert_file(main_db, 1, "playing.mp4", "0" * 64, utils.encode_global_msg_id(1, 501))

        service = SimpleNamespace(
            _closed=False,
            _is_closing=False,
            _shared_state=state,
            db_handler=main_db,
            metadata_manager=MagicMock(),
            buffer=None,
            preview_cache=None,
            _active_video_content_id=999,
            _transfer_service=SimpleNamespace(has_active_transfers=lambda: False, _is_closing=False),
        )

        async def _stop_on_sleep(_sec):
            service._active_video_content_id = None

        with (
            patch(
                "core_app.migrations.video_subblock_compat.upgrade_single_legacy_video_subblocks",
                AsyncMock(return_value="upgraded"),
            ),
            patch("core_app.migrations.video_subblock_compat.asyncio.sleep", side_effect=_stop_on_sleep) as sleep_mock,
        ):
            stats = await backfill_legacy_video_subblocks(service, busy_poll_seconds=0.05, inter_item_delay_seconds=0.0)

        assert stats["upgraded"] == 1
        sleep_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_download_raw_chunk_routes_to_owner_bot_and_avoids_blind_bots(self):
        from core_app.migrations.video_subblock_compat import _download_raw_chunk_for_backfill

        main = MagicMock(name="main")
        main.is_connected.return_value = True
        main._self_id = 500
        bot1 = MagicMock(name="bot1", tdrive_worker_id=7001, tdrive_worker_name="bot1")
        bot1.is_connected.return_value = True
        bot2 = MagicMock(name="bot2", tdrive_worker_id=7002, tdrive_worker_name="bot2")
        bot2.is_connected.return_value = True
        state = SimpleNamespace(
            client=main,
            clients_pool=[bot1, bot2],
            bot_cooldown_until={},
            get_telegram_group_id=lambda _g: -100123,
        )
        msg_bot2 = SimpleNamespace(id=4326, sender_id=7002, sender=SimpleNamespace(bot=True))
        main.get_messages = AsyncMock(return_value=[msg_bot2])
        dl_mock = AsyncMock(return_value=b"enc-bytes")

        with patch(
            "core_app.migrations.video_subblock_compat.telegram_comms.download_encrypted_chunk",
            dl_mock,
        ):
            data = await _download_raw_chunk_for_backfill(state, utils.encode_global_msg_id(1, 4326))

        assert data == b"enc-bytes"
        dl_mock.assert_awaited_once_with(bot2, -100123, 4326, parallel_workers=1)

    @pytest.mark.asyncio
    async def test_download_raw_chunk_unknown_bot_uses_main_prefetched_and_missing_returns_none(self):
        from core_app.migrations.video_subblock_compat import _download_raw_chunk_for_backfill

        main = MagicMock(name="main")
        main.is_connected.return_value = True
        main._self_id = 500
        bot1 = MagicMock(name="bot1", tdrive_worker_id=7001, tdrive_worker_name="bot1")
        bot1.is_connected.return_value = True
        state = SimpleNamespace(
            client=main,
            clients_pool=[bot1],
            bot_cooldown_until={},
            get_telegram_group_id=lambda _g: -100123,
        )
        msg_other = SimpleNamespace(id=4987, sender_id=99999, sender=SimpleNamespace(bot=True))
        main.get_messages = AsyncMock(return_value=[msg_other])
        dl_mock = AsyncMock(return_value=b"enc-main")

        with patch(
            "core_app.migrations.video_subblock_compat.telegram_comms.download_encrypted_chunk",
            dl_mock,
        ):
            data = await _download_raw_chunk_for_backfill(state, utils.encode_global_msg_id(1, 4987))

        assert data == b"enc-main"
        dl_mock.assert_awaited_once_with(main, -100123, 4987, parallel_workers=1, prefetched_msg=msg_other)

        # Missing message returns None without calling download_encrypted_chunk on any bot.
        main.get_messages = AsyncMock(return_value=[None])
        dl_mock.reset_mock()
        with patch(
            "core_app.migrations.video_subblock_compat.telegram_comms.download_encrypted_chunk",
            dl_mock,
        ):
            missing = await _download_raw_chunk_for_backfill(state, utils.encode_global_msg_id(1, 4988))

        assert missing is None
        dl_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_sync_failure_skips_deleting_replaced_messages(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        file_hash = "ab" * 32
        key = cr.generate_key(file_hash[:32], file_hash[-32:])
        old_map_id = utils.encode_global_msg_id(1, 980)
        p1_old = utils.encode_global_msg_id(1, 181)
        new_p1 = utils.encode_global_msg_id(1, 281)
        new_map_id = utils.encode_global_msg_id(1, 981)
        fid, _ = _insert_file(main_db, 1, "nosync.mp4", file_hash, old_map_id, size=1024)

        enc_p1 = cr.encrypt(_make_faststart_bytes(), key)
        metadata_manager = MagicMock()
        metadata_manager._map_cache = {}
        metadata_manager.fetch_map_file = AsyncMock(return_value={str(fid): {"c": [[1, p1_old, "h1"]], "m": {}}})
        metadata_manager.save_map_file = AsyncMock(return_value=new_map_id)

        for sync_behavior in (AsyncMock(return_value=False), AsyncMock(side_effect=RuntimeError("offline"))):
            metadata_manager.sync_db_to_cloud = sync_behavior
            FileRepository(main_db).update_file_map_and_format_ver(fid, old_map_id, None)
            del_mock = AsyncMock(return_value=2)
            with (
                patch(
                    "core_app.migrations.video_subblock_compat._download_raw_chunk_for_backfill",
                    AsyncMock(return_value=enc_p1),
                ),
                patch(
                    "core_app.migrations.video_subblock_compat._upload_subblocked_chunk_for_backfill",
                    AsyncMock(return_value=(new_p1, "new_h1")),
                ),
                patch("core_app.migrations.video_subblock_compat._delete_cloud_messages_best_effort", del_mock),
                patch(
                    "core_app.migrations.video_subblock_compat.telegram_comms.check_and_rotate_group_if_needed",
                    new_callable=AsyncMock,
                ),
            ):
                outcome = await upgrade_single_legacy_video_subblocks(
                    {"file_id": fid, "name": "nosync.mp4", "hash": file_hash, "map_msg_id": old_map_id},
                    main_db,
                    metadata_manager,
                    state,
                )
            assert outcome == "upgraded"
            del_mock.assert_not_awaited()
            assert _read_current_map_msg_id(main_db, fid) == new_map_id

    @pytest.mark.asyncio
    async def test_non_video_forwarded_batch_stamped_and_downgrade_guard_respected(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        fid_doc, _ = _insert_file(main_db, 1, "notes.pdf", "c1" * 32, utils.encode_global_msg_id(1, 601))
        fid_fwd, _ = _insert_file(
            main_db, 1, "clip.mp4", "c2" * 32, utils.encode_global_msg_id(1, 602), forward_key="fwd-key-1"
        )
        fid_future, _ = _insert_file(main_db, 1, "future.mp4", "c3" * 32, utils.encode_global_msg_id(1, 603))
        FileRepository(main_db).update_file_format_ver(fid_future, "9.9.9")

        mm = MagicMock()
        mm.fetch_map_file = AsyncMock()
        mm.sync_db_to_cloud = AsyncMock(return_value=True)
        service = SimpleNamespace(
            _closed=False,
            _is_closing=False,
            _shared_state=state,
            db_handler=main_db,
            metadata_manager=mm,
            buffer=None,
            preview_cache=None,
            _active_video_content_id=None,
            _transfer_service=SimpleNamespace(has_active_transfers=lambda: False, _is_closing=False),
        )

        stats = await backfill_legacy_video_subblocks(service, inter_item_delay_seconds=0.0)
        assert stats["stamped"] == 2
        assert stats["upgraded"] == 0
        mm.fetch_map_file.assert_not_awaited()
        mm.sync_db_to_cloud.assert_awaited_once()

        with main_db.locked_connection() as conn:
            vers = {row["id"]: row["format_ver"] for row in conn.execute("SELECT id, format_ver FROM files").fetchall()}
        assert vers[fid_doc] == APP_VERSION
        assert vers[fid_fwd] == APP_VERSION
        assert vers[fid_future] == "9.9.9"

    @pytest.mark.asyncio
    async def test_multi_version_rule_table_runs_only_pending_rules(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        fid, _ = _insert_file(main_db, 1, "movie.mp4", "d1" * 32, utils.encode_global_msg_id(1, 701))
        FileRepository(main_db).update_file_format_ver(fid, "2.5.0")

        ran: list[str] = []

        async def _rule_old(*_args, **_kwargs):
            ran.append("old")
            return "upgraded"

        async def _rule_new(*_args, **_kwargs):
            ran.append("new")
            return "upgraded"

        custom_rules = (
            FileFormatRule("old_rule", SUBBLOCK_FORMAT_VERSION, frozenset({".mp4"}), True, _rule_old),
            FileFormatRule("new_rule", "2.6.0", frozenset({".mp4"}), True, _rule_new),
        )
        mm = MagicMock()
        mm.sync_db_to_cloud = AsyncMock(return_value=True)
        service = SimpleNamespace(
            _closed=False,
            _is_closing=False,
            _shared_state=state,
            db_handler=main_db,
            metadata_manager=mm,
            buffer=None,
            preview_cache=None,
            _active_video_content_id=None,
            _transfer_service=SimpleNamespace(has_active_transfers=lambda: False, _is_closing=False),
        )

        with patch("core_app.migrations.video_subblock_compat.FILE_FORMAT_MIGRATION_RULES", custom_rules):
            stats = await backfill_legacy_video_subblocks(service, inter_item_delay_seconds=0.0)

        assert ran == ["new"]
        assert stats["upgraded"] == 1
        with main_db.locked_connection() as conn:
            ver_row = conn.execute("SELECT format_ver FROM files WHERE id = ?", (fid,)).fetchone()
        assert ver_row["format_ver"] == APP_VERSION
        assert len(FILE_FORMAT_MIGRATION_RULES) >= 1

    @pytest.mark.asyncio
    async def test_backfill_batches_map_prefetch_and_fast_stamps_legacy_sbv(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        fids_sbv: list[int] = []
        mids_sbv: list[int] = []
        for idx in range(25):
            mid = utils.encode_global_msg_id(1, 2000 + idx)
            fid, _ = _insert_file(main_db, 1, f"done_{idx}.mp4", f"{idx:02x}" * 32, mid)
            fids_sbv.append(fid)
            mids_sbv.append(mid)

        mid_upgrade = utils.encode_global_msg_id(1, 3000)
        fid_upgrade, _ = _insert_file(main_db, 1, "todo.mp4", "ee" * 32, mid_upgrade, size=1024)
        new_mid = utils.encode_global_msg_id(1, 3001)
        new_p1 = utils.encode_global_msg_id(1, 3002)
        key = cr.generate_key(("ee" * 32)[:32], ("ee" * 32)[-32:])
        enc_p1 = cr.encrypt(_make_faststart_bytes(), key)

        prefetched_payload = {
            mid: {str(fid): {"c": [[1, utils.encode_global_msg_id(1, 4000 + i), "h"]], "m": {"sb_v": 1}}}
            for i, (fid, mid) in enumerate(zip(fids_sbv, mids_sbv))
        }
        prefetched_payload[mid_upgrade] = {
            str(fid_upgrade): {"c": [[1, utils.encode_global_msg_id(1, 4999), "h_old"]], "m": {}}
        }

        mm = MagicMock()
        mm._map_cache = {}
        mm._fetch_map_files_batch = AsyncMock(return_value=prefetched_payload)
        mm.fetch_map_file = AsyncMock()
        mm.save_map_file = AsyncMock(return_value=new_mid)
        mm.sync_db_to_cloud = AsyncMock(return_value=True)
        service = SimpleNamespace(
            _closed=False,
            _is_closing=False,
            _shared_state=state,
            db_handler=main_db,
            metadata_manager=mm,
            buffer=None,
            preview_cache=None,
            _active_video_content_id=None,
            _transfer_service=SimpleNamespace(has_active_transfers=lambda: False, _is_closing=False),
        )

        with (
            patch(
                "core_app.migrations.video_subblock_compat._download_raw_chunk_for_backfill",
                AsyncMock(return_value=enc_p1),
            ),
            patch(
                "core_app.migrations.video_subblock_compat._upload_subblocked_chunk_for_backfill",
                AsyncMock(return_value=(new_p1, "new_h1")),
            ),
            patch(
                "core_app.migrations.video_subblock_compat._delete_cloud_messages_best_effort",
                AsyncMock(return_value=2),
            ),
            patch(
                "core_app.migrations.video_subblock_compat.telegram_comms.check_and_rotate_group_if_needed",
                new_callable=AsyncMock,
            ),
        ):
            stats = await backfill_legacy_video_subblocks(service, inter_item_delay_seconds=0.0)

        mm._fetch_map_files_batch.assert_awaited_once_with(
            state.client, state.api_id, mids_sbv + [mid_upgrade], evict_cache=False
        )
        mm.fetch_map_file.assert_not_awaited()
        assert stats["already_upgraded"] == 25
        assert stats["upgraded"] == 1
        with main_db.locked_connection() as conn:
            vers = {row["id"]: row["format_ver"] for row in conn.execute("SELECT id, format_ver FROM files").fetchall()}
        assert all(vers[fid] == APP_VERSION for fid in fids_sbv)
        assert vers[fid_upgrade] == APP_VERSION

    @pytest.mark.asyncio
    async def test_backfill_batches_sender_probe_sync_and_deletion(self, in_memory_db):
        main_db = in_memory_db.main_db
        state = _make_shared_state()
        f1_hash = "1a" * 32
        f2_hash = "2b" * 32
        m1_old = utils.encode_global_msg_id(1, 5101)
        m2_old = utils.encode_global_msg_id(1, 5102)
        p1_old = utils.encode_global_msg_id(1, 6101)
        p2_old = utils.encode_global_msg_id(1, 6102)
        fid1, _ = _insert_file(main_db, 1, "v1.mp4", f1_hash, m1_old, size=1024)
        fid2, _ = _insert_file(main_db, 1, "v2.mp4", f2_hash, m2_old, size=1024)

        k1 = cr.generate_key(f1_hash[:32], f1_hash[-32:])
        k2 = cr.generate_key(f2_hash[:32], f2_hash[-32:])
        enc1 = cr.encrypt(_make_faststart_bytes(), k1)
        enc2 = cr.encrypt(_make_faststart_bytes(), k2)

        state.client.get_messages = AsyncMock(
            return_value=[SimpleNamespace(id=6101, sender_id=1), SimpleNamespace(id=6102, sender_id=1)]
        )
        prefetched_maps = {
            m1_old: {str(fid1): {"c": [[1, p1_old, "h1"]], "m": {}}},
            m2_old: {str(fid2): {"c": [[1, p2_old, "h2"]], "m": {}}},
        }
        new_map_seq = iter([utils.encode_global_msg_id(1, 7101), utils.encode_global_msg_id(1, 7102)])
        new_chunk_seq = iter(
            [(utils.encode_global_msg_id(1, 8101), "nh1"), (utils.encode_global_msg_id(1, 8102), "nh2")]
        )

        mm = MagicMock()
        mm._map_cache = {}
        mm._fetch_map_files_batch = AsyncMock(return_value=prefetched_maps)
        mm.fetch_map_file = AsyncMock()
        mm.save_map_file = AsyncMock(side_effect=lambda *_args: next(new_map_seq))
        mm.sync_db_to_cloud = AsyncMock(return_value=True)
        service = SimpleNamespace(
            _closed=False,
            _is_closing=False,
            _shared_state=state,
            db_handler=main_db,
            metadata_manager=mm,
            buffer=None,
            preview_cache=None,
            _active_video_content_id=None,
            _transfer_service=SimpleNamespace(has_active_transfers=lambda: False, _is_closing=False),
        )
        del_mock = AsyncMock(return_value=4)
        raw_dl_map = {6101: enc1, 6102: enc2}

        async def _fake_dl_enc(_client, _gid, raw_id, **_kwargs):
            return raw_dl_map[raw_id]

        with (
            patch(
                "core_app.migrations.video_subblock_compat.telegram_comms.download_encrypted_chunk",
                side_effect=_fake_dl_enc,
            ),
            patch(
                "core_app.migrations.video_subblock_compat._upload_subblocked_chunk_for_backfill",
                AsyncMock(side_effect=lambda *_args: next(new_chunk_seq)),
            ),
            patch("core_app.migrations.video_subblock_compat._delete_cloud_messages_best_effort", del_mock),
            patch(
                "core_app.migrations.video_subblock_compat.telegram_comms.check_and_rotate_group_if_needed",
                new_callable=AsyncMock,
            ),
        ):
            stats = await backfill_legacy_video_subblocks(service, inter_item_delay_seconds=0.0)

        assert stats["upgraded"] == 2
        # Single batched sender probe for both videos, single cloud DB sync, single batched delete.
        state.client.get_messages.assert_awaited_once_with(state.group_id, ids=[6101, 6102])
        mm.sync_db_to_cloud.assert_awaited_once()
        del_mock.assert_awaited_once()
        deleted_ids = set(del_mock.call_args.args[2])
        assert deleted_ids == {p1_old, m1_old, p2_old, m2_old}

        # When cloud sync fails for a slice, batched deletion must be skipped.
        m3_old = utils.encode_global_msg_id(1, 5201)
        m4_old = utils.encode_global_msg_id(1, 5202)
        p3_old = utils.encode_global_msg_id(1, 6201)
        p4_old = utils.encode_global_msg_id(1, 6202)
        f3_hash = "3c" * 32
        f4_hash = "4d" * 32
        fid3, _ = _insert_file(main_db, 1, "v3.mp4", f3_hash, m3_old, size=1024)
        fid4, _ = _insert_file(main_db, 1, "v4.mp4", f4_hash, m4_old, size=1024)
        raw_dl_map[6201] = cr.encrypt(_make_faststart_bytes(), cr.generate_key(f3_hash[:32], f3_hash[-32:]))
        raw_dl_map[6202] = cr.encrypt(_make_faststart_bytes(), cr.generate_key(f4_hash[:32], f4_hash[-32:]))
        state.client.get_messages = AsyncMock(
            return_value=[SimpleNamespace(id=6201, sender_id=1), SimpleNamespace(id=6202, sender_id=1)]
        )
        mm._fetch_map_files_batch = AsyncMock(
            return_value={
                m3_old: {str(fid3): {"c": [[1, p3_old, "h3"]], "m": {}}},
                m4_old: {str(fid4): {"c": [[1, p4_old, "h4"]], "m": {}}},
            }
        )
        new_map_seq2 = iter([utils.encode_global_msg_id(1, 7201), utils.encode_global_msg_id(1, 7202)])
        new_chunk_seq2 = iter(
            [(utils.encode_global_msg_id(1, 8201), "nh3"), (utils.encode_global_msg_id(1, 8202), "nh4")]
        )
        mm.save_map_file = AsyncMock(side_effect=lambda *_args: next(new_map_seq2))
        mm.sync_db_to_cloud = AsyncMock(return_value=False)
        del_mock2 = AsyncMock(return_value=4)
        with (
            patch(
                "core_app.migrations.video_subblock_compat.telegram_comms.download_encrypted_chunk",
                side_effect=_fake_dl_enc,
            ),
            patch(
                "core_app.migrations.video_subblock_compat._upload_subblocked_chunk_for_backfill",
                AsyncMock(side_effect=lambda *_args: next(new_chunk_seq2)),
            ),
            patch("core_app.migrations.video_subblock_compat._delete_cloud_messages_best_effort", del_mock2),
            patch(
                "core_app.migrations.video_subblock_compat.telegram_comms.check_and_rotate_group_if_needed",
                new_callable=AsyncMock,
            ),
        ):
            stats2 = await backfill_legacy_video_subblocks(service, inter_item_delay_seconds=0.0)
        assert stats2["upgraded"] == 2
        del_mock2.assert_not_awaited()
