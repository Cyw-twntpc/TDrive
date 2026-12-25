"""Unit tests for atomic two-phase batch file renaming."""

import pytest

from core_app.application.file_system.file_service import FileService
from core_app.core import errors
from core_app.core.errors import ErrorCode
from core_app.infrastructure.database.main_db.database import FOLDER_TYPE_SHARED_ROOT
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository

pytestmark = pytest.mark.unit


def _add_sample_file(file_repo: FileRepository, folder_id: int, name: str, digest_seed: str) -> int:
    _fid, map_id = file_repo.add_file(
        folder_id,
        name,
        1700000000.0,
        file_hash=digest_seed.ljust(64, "0"),
        size=1024.0,
    )
    return int(map_id)


def _names_in_folder(main_db, folder_id: int) -> dict[int, str]:
    with main_db.locked_connection() as conn:
        rows = conn.execute(
            "SELECT id, name FROM file_folder_map WHERE folder_id = ?",
            (folder_id,),
        ).fetchall()
    return {int(r["id"]): str(r["name"]) for r in rows}


def test_batch_rename_happy_path_and_undo_roundtrip(in_memory_db):
    repo = FileRepository(in_memory_db.main_db)
    id_a = _add_sample_file(repo, 1, "raw_a.jpg", "a")
    id_b = _add_sample_file(repo, 1, "raw_b.jpg", "b")

    renamed = repo.batch_rename_files([(id_a, "trip_01.jpg"), (id_b, "trip_02.jpg")])
    assert renamed == [
        {"id": id_a, "old_name": "raw_a.jpg", "new_name": "trip_01.jpg", "folder_id": 1},
        {"id": id_b, "old_name": "raw_b.jpg", "new_name": "trip_02.jpg", "folder_id": 1},
    ]
    assert _names_in_folder(in_memory_db.main_db, 1) == {id_a: "trip_01.jpg", id_b: "trip_02.jpg"}

    # Undo restores original names atomically.
    undo = repo.batch_rename_files([(e["id"], e["old_name"]) for e in renamed])
    assert len(undo) == 2
    assert _names_in_folder(in_memory_db.main_db, 1) == {id_a: "raw_a.jpg", id_b: "raw_b.jpg"}


def test_batch_rename_cyclic_swap_and_chain_shift(in_memory_db):
    repo = FileRepository(in_memory_db.main_db)
    id_1 = _add_sample_file(repo, 1, "01.jpg", "1")
    id_2 = _add_sample_file(repo, 1, "02.jpg", "2")
    id_3 = _add_sample_file(repo, 1, "03.jpg", "3")

    # Swap 01 <-> 02 and keep 03 unchanged.
    swapped = repo.batch_rename_files([(id_1, "02.jpg"), (id_2, "01.jpg"), (id_3, "03.jpg")])
    assert len(swapped) == 2
    assert _names_in_folder(in_memory_db.main_db, 1) == {id_1: "02.jpg", id_2: "01.jpg", id_3: "03.jpg"}

    # Chain shift 01 -> 02 -> 03 -> 04.
    shifted = repo.batch_rename_files([(id_2, "02.jpg"), (id_1, "03.jpg"), (id_3, "04.jpg")])
    assert len(shifted) == 3
    assert _names_in_folder(in_memory_db.main_db, 1) == {id_2: "02.jpg", id_1: "03.jpg", id_3: "04.jpg"}


def test_batch_rename_cross_folder_search_rename(in_memory_db):
    main_db = in_memory_db.main_db
    folder_repo = FolderRepository(main_db)
    file_repo = FileRepository(main_db)

    sub_a = folder_repo.add_folder(1, "FolderA")
    sub_b = folder_repo.add_folder(1, "FolderB")
    id_a = _add_sample_file(file_repo, sub_a, "photo.jpg", "c")
    id_b = _add_sample_file(file_repo, sub_b, "photo.jpg", "d")

    # Same target name across different folders must succeed.
    res = file_repo.batch_rename_files([(id_a, "renamed.jpg"), (id_b, "renamed.jpg")])
    assert len(res) == 2
    assert _names_in_folder(main_db, sub_a) == {id_a: "renamed.jpg"}
    assert _names_in_folder(main_db, sub_b) == {id_b: "renamed.jpg"}


def test_batch_rename_collision_and_invalid_name_rollback(in_memory_db):
    main_db = in_memory_db.main_db
    repo = FileRepository(main_db)
    id_a = _add_sample_file(repo, 1, "a.txt", "e")
    id_b = _add_sample_file(repo, 1, "b.txt", "f")
    _existing = _add_sample_file(repo, 1, "taken.txt", "g")

    with pytest.raises(errors.ItemAlreadyExistsError):
        repo.batch_rename_files([(id_a, "new_a.txt"), (id_b, "taken.txt")])
    # Transaction rolled back: id_a must keep original name.
    assert _names_in_folder(main_db, 1)[id_a] == "a.txt"
    assert _names_in_folder(main_db, 1)[id_b] == "b.txt"

    with pytest.raises(errors.ItemAlreadyExistsError):
        repo.batch_rename_files([(id_a, "dup.txt"), (id_b, "dup.txt")])
    assert _names_in_folder(main_db, 1)[id_a] == "a.txt"

    for bad_name in ("bad/name.txt", "trailing.", "trailing ", "", "..", "a" * 256):
        with pytest.raises(errors.InvalidNameError):
            repo.batch_rename_files([(id_a, bad_name), (id_b, "ok_b.txt")])
    assert _names_in_folder(main_db, 1)[id_b] == "b.txt"


def test_batch_rename_blocks_shared_zone_and_trash(in_memory_db):
    main_db = in_memory_db.main_db
    file_repo = FileRepository(main_db)
    folder_repo = FolderRepository(main_db)
    trash_repo = TrashRepository(main_db)

    with main_db.locked_connection() as conn:
        shared_root = conn.execute(
            "SELECT id FROM folders WHERE folder_type = ?",
            (FOLDER_TYPE_SHARED_ROOT,),
        ).fetchone()["id"]
    shared_child = folder_repo.add_folder(shared_root, "SharedPack")
    shared_file = _add_sample_file(file_repo, shared_child, "s1.jpg", "11")
    with pytest.raises(errors.InvalidOperationError):
        file_repo.batch_rename_files([(shared_file, "s2.jpg")])

    normal_file = _add_sample_file(file_repo, 1, "t1.jpg", "22")
    trash_repo.soft_delete_item(normal_file, "file")
    with pytest.raises(errors.InvalidOperationError):
        file_repo.batch_rename_files([(normal_file, "t2.jpg")])


@pytest.mark.asyncio
async def test_file_service_batch_rename_error_mapping(in_memory_db):
    repo = FileRepository(in_memory_db.main_db)
    id_a = _add_sample_file(repo, 1, "svc_a.jpg", "33")
    id_b = _add_sample_file(repo, 1, "svc_b.jpg", "44")
    svc = FileService.__new__(FileService)

    empty_res = await svc.batch_rename_files([])
    assert empty_res == {"success": False, "error_code": ErrorCode.INVALID_OPERATION}

    folder_res = await svc.batch_rename_files([{"id": id_a, "new_name": "x.jpg", "type": "folder"}])
    assert folder_res == {"success": False, "error_code": ErrorCode.INVALID_OPERATION}

    missing_res = await svc.batch_rename_files([{"id": 999999, "new_name": "x.jpg", "type": "file"}])
    assert missing_res == {"success": False, "error_code": ErrorCode.PATH_NOT_FOUND}

    dup_res = await svc.batch_rename_files(
        [
            {"id": id_a, "new_name": "same.jpg", "type": "file"},
            {"id": id_b, "new_name": "same.jpg", "type": "file"},
        ]
    )
    assert dup_res == {"success": False, "error_code": ErrorCode.ITEM_ALREADY_EXISTS}

    ok_res = await svc.batch_rename_files(
        [
            {"id": id_a, "new_name": "svc_01.jpg", "type": "file"},
            {"id": id_b, "new_name": "svc_02.jpg", "type": "file"},
        ]
    )
    assert ok_res["success"] is True
    assert ok_res["count"] == 2
