"""Unit contract tests for HealthQueryRepository active-file and exclusion SQL filters."""

from __future__ import annotations

import pytest

from core_app.infrastructure.database.main_db.database import FOLDER_TYPE_SHARED_ROOT
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.health_query_repository import (
    HealthQueryRepository,
    _build_ext_like_clause,
)


@pytest.mark.unit
class TestHealthQueryRepository:
    """Verify HealthQueryRepository candidate queries exclude Trash and Shared Zone items."""

    def test_build_ext_like_clause_empty_and_sorted(self):
        assert _build_ext_like_clause([]) == ("", [])
        clause, params = _build_ext_like_clause({".MP4", ".jpg"})
        assert clause == "AND (LOWER(m.name) LIKE ? OR LOWER(m.name) LIKE ?)"
        assert params == ["%.jpg", "%.mp4"]

    def test_query_l2_candidates_filters_active_missing_thumbs_and_excludes_trash_and_shared(self, in_memory_db):
        main_db = in_memory_db.main_db
        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)
        health_repo = HealthQueryRepository(main_db, file_repo=file_repo)

        conn = main_db._get_conn()
        root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()["id"]
        recycle_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'Recycle Bin'").fetchone()[
            "id"
        ]

        active_folder = folder_repo.add_folder(root_id, "Photos")
        shared_folder = folder_repo.add_folder(root_id, "SharedZone")
        conn.execute("UPDATE folders SET folder_type = ? WHERE id = ?", (FOLDER_TYPE_SHARED_ROOT, shared_folder))
        conn.commit()

        # Active image missing thumbnail -> should appear
        active_id, _ = file_repo.add_file(
            folder_id=active_folder,
            name="holiday.jpg",
            size=4096,
            file_hash="hash_active_jpg",
            modif_date_ts=1_700_000_000.0,
            map_msg_id=(1 << 32) | 10,
        )
        # Non-media file -> should NOT appear in missing_thumb
        file_repo.add_file(
            folder_id=active_folder,
            name="notes.txt",
            size=1024,
            file_hash="hash_notes_txt",
            modif_date_ts=1_700_000_000.0,
            map_msg_id=(1 << 32) | 11,
        )
        # Trashed image -> add normally then move to trash so it must be excluded
        trashed_file_id, _ = file_repo.add_file(
            folder_id=active_folder,
            name="trashed.jpg",
            size=4096,
            file_hash="hash_trashed_jpg",
            modif_date_ts=1_700_000_000.0,
            map_msg_id=(1 << 32) | 12,
        )
        trashed_map_id = conn.execute(
            "SELECT id FROM file_folder_map WHERE file_id = ?", (trashed_file_id,)
        ).fetchone()["id"]
        conn.execute(
            "UPDATE file_folder_map SET folder_id = ? WHERE id = ?",
            (recycle_id, trashed_map_id),
        )
        conn.commit()
        # Shared-zone image -> must be excluded
        file_repo.add_file(
            folder_id=shared_folder,
            name="shared.jpg",
            size=4096,
            file_hash="hash_shared_jpg",
            modif_date_ts=1_700_000_000.0,
            map_msg_id=(1 << 32) | 13,
        )

        rows = health_repo.query_l2_candidates("missing_thumb", cursor_file_id=0, limit=50)
        assert [r["file_id"] for r in rows] == [active_id]

        # By-hash query should return the same single active row
        by_hash = health_repo.query_l2_candidates_by_hashes(
            "missing_thumb", {"hash_active_jpg", "hash_trashed_jpg", "hash_shared_jpg"}, limit=10
        )
        assert [r["file_id"] for r in by_hash] == [active_id]
        assert health_repo.query_l2_candidates_by_hashes("missing_thumb", set(), limit=10) == []

    def test_query_single_active_file_and_pack_members(self, in_memory_db):
        main_db = in_memory_db.main_db
        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)
        health_repo = HealthQueryRepository(main_db, file_repo=file_repo)

        conn = main_db._get_conn()
        root_id = conn.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'TDrive'").fetchone()["id"]
        folder_id = folder_repo.add_folder(root_id, "Gallery")

        file_id, _ = file_repo.add_file(
            folder_id=folder_id,
            name="clip.mp4",
            size=8192,
            file_hash="hash_clip_mp4",
            modif_date_ts=1_700_000_000.0,
            map_msg_id=(1 << 32) | 20,
        )
        pack_id = (1 << 32) | 999
        conn.execute("UPDATE files SET has_thumb = 1, thumb_pack_msg_id = ? WHERE id = ?", (pack_id, file_id))
        conn.commit()

        single = health_repo.query_single_active_file(file_id)
        assert single is not None
        assert single["name"] == "clip.mp4"
        assert health_repo.query_single_active_file(999_999) is None

        pack_rows = health_repo.query_active_files_in_pack(pack_id)
        assert [r["file_id"] for r in pack_rows] == [file_id]
