"""
Isolated unit tests for BaseRepository utility methods.
Tests _format_size, _format_timestamp, _is_valid_item_name,
_check_name_collision, _update_folder_size_recursively, _get_recycle_bin_id.
"""

import time
import pytest

from core_app.infrastructure.database.main_db.repositories.base_repository import BaseRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.core.errors import ItemAlreadyExistsError


@pytest.fixture
def base_repo(in_memory_db):
    return BaseRepository(db_connection=in_memory_db.main_db)


@pytest.fixture
def folder_repo(in_memory_db):
    return FolderRepository(db_connection=in_memory_db.main_db)


@pytest.fixture
def file_repo(in_memory_db):
    return FileRepository(db_connection=in_memory_db.main_db)


# ──────────────────────────────────────────────────────────────────────────────
# _format_size
# ──────────────────────────────────────────────────────────────────────────────


class TestFormatSize:
    def test_zero_bytes(self, base_repo):
        assert base_repo._format_size(0) == "0 B"

    def test_none_returns_zero(self, base_repo):
        assert base_repo._format_size(None) == "0 B"

    def test_string_returns_zero(self, base_repo):
        assert base_repo._format_size("not_a_number") == "0 B"

    def test_bytes(self, base_repo):
        assert base_repo._format_size(512) == "512 B"

    def test_kilobytes(self, base_repo):
        assert base_repo._format_size(2048) == "2.0 KB"

    def test_megabytes(self, base_repo):
        assert base_repo._format_size(5 * 1024 * 1024) == "5.0 MB"

    def test_gigabytes(self, base_repo):
        assert base_repo._format_size(3 * 1024**3) == "3.0 GB"

    def test_terabytes(self, base_repo):
        assert base_repo._format_size(2 * 1024**4) == "2.0 TB"

    def test_fractional_kilobytes(self, base_repo):
        assert base_repo._format_size(1536) == "1.5 KB"

    def test_negative_returns_negative(self, base_repo):
        assert base_repo._format_size(-100) == "-100 B"


# ──────────────────────────────────────────────────────────────────────────────
# _format_timestamp
# ──────────────────────────────────────────────────────────────────────────────


class TestFormatTimestamp:
    def test_none_returns_dash(self, base_repo):
        assert base_repo._format_timestamp(None) == "-"

    def test_valid_timestamp_format(self, base_repo):
        ts = 1700000000
        result = base_repo._format_timestamp(ts)
        assert "/" in result
        assert ("AM" in result) or ("PM" in result) or ("上午" in result) or ("下午" in result)

    def test_zero_timestamp(self, base_repo):
        result = base_repo._format_timestamp(0)
        assert "/" in result

    def test_invalid_timestamp_returns_dash(self, base_repo):
        result = base_repo._format_timestamp(float("nan"))
        assert result == "-"


# ──────────────────────────────────────────────────────────────────────────────
# _is_valid_item_name
# ──────────────────────────────────────────────────────────────────────────────


class TestIsValidItemName:
    def test_valid_name(self, base_repo):
        assert base_repo._is_valid_item_name("document.txt") is True

    def test_empty_string(self, base_repo):
        assert base_repo._is_valid_item_name("") is False

    def test_none(self, base_repo):
        assert base_repo._is_valid_item_name(None) is False

    def test_single_dot(self, base_repo):
        assert base_repo._is_valid_item_name(".") is False

    def test_double_dot(self, base_repo):
        assert base_repo._is_valid_item_name("..") is False

    def test_slash(self, base_repo):
        assert base_repo._is_valid_item_name("my/file") is False

    def test_backslash(self, base_repo):
        assert base_repo._is_valid_item_name("my\\file") is False

    def test_colon(self, base_repo):
        assert base_repo._is_valid_item_name("file:name") is False

    def test_question_mark(self, base_repo):
        assert base_repo._is_valid_item_name("file?") is False

    def test_asterisk(self, base_repo):
        assert base_repo._is_valid_item_name("file*") is False

    def test_angle_brackets(self, base_repo):
        assert base_repo._is_valid_item_name("<file>") is False

    def test_pipe(self, base_repo):
        assert base_repo._is_valid_item_name("file|name") is False


# ──────────────────────────────────────────────────────────────────────────────
# _check_name_collision
# ──────────────────────────────────────────────────────────────────────────────


class TestCheckNameCollision:
    def test_no_collision_folder(self, base_repo, in_memory_db):
        conn = in_memory_db.main_db._get_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
        root_id = cursor.fetchone()["id"]
        base_repo._check_name_collision(cursor, root_id, "brand_new_folder", "folder")

    def test_collision_folder_raises(self, base_repo, in_memory_db):
        folder_repo = FolderRepository(db_connection=in_memory_db.main_db)
        conn = in_memory_db.main_db._get_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
        root_id = cursor.fetchone()["id"]
        folder_repo.add_folder(root_id, "collision_test")
        with pytest.raises(ItemAlreadyExistsError):
            base_repo._check_name_collision(cursor, root_id, "collision_test", "folder")

    def test_exclude_id_skips_self(self, base_repo, in_memory_db):
        folder_repo = FolderRepository(db_connection=in_memory_db.main_db)
        conn = in_memory_db.main_db._get_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
        root_id = cursor.fetchone()["id"]
        fid = folder_repo.add_folder(root_id, "rename_me")
        base_repo._check_name_collision(cursor, root_id, "rename_me", "folder", exclude_id=fid)

    def test_no_collision_file(self, base_repo, in_memory_db):
        conn = in_memory_db.main_db._get_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
        root_id = cursor.fetchone()["id"]
        base_repo._check_name_collision(cursor, root_id, "unique_file.txt", "file")

    def test_collision_file_raises(self, base_repo, in_memory_db, file_repo):
        conn = in_memory_db.main_db._get_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
        root_id = cursor.fetchone()["id"]
        file_repo.add_file(root_id, "dup.txt", time.time(), file_hash="h1", size=10)
        with pytest.raises(ItemAlreadyExistsError):
            base_repo._check_name_collision(cursor, root_id, "dup.txt", "file")


# ──────────────────────────────────────────────────────────────────────────────
# _update_folder_size_recursively
# ──────────────────────────────────────────────────────────────────────────────


class TestUpdateFolderSizeRecursively:
    def test_updates_parent_chain(self, base_repo, in_memory_db, folder_repo):
        conn = in_memory_db.main_db._get_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'")
        root_id = cursor.fetchone()["id"]
        child_id = folder_repo.add_folder(root_id, "child_size_test")

        base_repo._update_folder_size_recursively(cursor, child_id, 500)
        cursor.execute("SELECT total_size FROM folders WHERE id = ?", (child_id,))
        assert cursor.fetchone()["total_size"] == 500

        cursor.execute("SELECT total_size FROM folders WHERE id = ?", (root_id,))
        root_size = cursor.fetchone()["total_size"]
        assert root_size >= 500


# ──────────────────────────────────────────────────────────────────────────────
# _get_recycle_bin_id
# ──────────────────────────────────────────────────────────────────────────────


class TestGetRecycleBinId:
    def test_returns_recycle_bin_id(self, base_repo, in_memory_db):
        conn = in_memory_db.main_db._get_conn()
        cursor = conn.cursor()
        rb_id = base_repo._get_recycle_bin_id(cursor)
        assert rb_id is not None
        cursor.execute("SELECT name FROM folders WHERE id = ?", (rb_id,))
        assert cursor.fetchone()["name"] == "Recycle Bin"
