"""
Unit tests for FileRepository.search_db_items:
- FTS5 prefix matching, global vs scoped search, recursive CTE,
  batch callback, sanitization, empty results, formatted fields.
"""

import time
import pytest

from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository


@pytest.fixture
def seeded_db(in_memory_db):
    main_db = in_memory_db.main_db
    file_repo = FileRepository(main_db)
    folder_repo = FolderRepository(main_db)

    tree = folder_repo.get_folder_tree()
    root_id = tree[0]["id"]

    sub_id = folder_repo.add_folder(root_id, "SearchTarget")

    file_repo.add_file(
        folder_id=root_id, name="document_alpha.txt", modif_date_ts=time.time(), file_hash="hash_alpha", size=1024
    )
    file_repo.add_file(
        folder_id=sub_id, name="document_beta.md", modif_date_ts=time.time(), file_hash="hash_beta", size=2048
    )
    file_repo.add_file(
        folder_id=root_id, name="image_photo.jpg", modif_date_ts=time.time(), file_hash="hash_photo", size=4096
    )
    file_repo.add_file(
        folder_id=sub_id, name="spreadsheet.xlsx", modif_date_ts=time.time(), file_hash="hash_sheet", size=8192
    )

    folder_repo.add_folder(sub_id, "document_subfolder")

    main_db.rebuild_search_index()
    return {"file_repo": file_repo, "folder_repo": folder_repo, "root_id": root_id, "sub_id": sub_id}


class TestSearchGlobal:
    def test_global_search_root_folder(self, seeded_db):
        file_repo = seeded_db["file_repo"]
        root_id = seeded_db["root_id"]
        results = {"folders": [], "files": []}
        file_repo.search_db_items(
            "document",
            root_id,
            lambda batch: (
                results["folders"].extend(batch.get("folders", [])),
                results["files"].extend(batch.get("files", [])),
            ),
        )
        all_names = [f["name"] for f in results["files"]] + [f["name"] for f in results["folders"]]
        assert any("document" in n.lower() for n in all_names)

    def test_scoped_search_subfolder(self, seeded_db):
        file_repo = seeded_db["file_repo"]
        sub_id = seeded_db["sub_id"]
        results = {"folders": [], "files": []}
        file_repo.search_db_items(
            "document",
            sub_id,
            lambda batch: (
                results["folders"].extend(batch.get("folders", [])),
                results["files"].extend(batch.get("files", [])),
            ),
        )
        all_names = [f["name"] for f in results["files"]] + [f["name"] for f in results["folders"]]
        for name in all_names:
            assert "document" in name.lower()

    def test_prefix_matching(self, seeded_db):
        file_repo = seeded_db["file_repo"]
        root_id = seeded_db["root_id"]
        results = {"folders": [], "files": []}
        file_repo.search_db_items(
            "doc",
            root_id,
            lambda batch: (
                results["folders"].extend(batch.get("folders", [])),
                results["files"].extend(batch.get("files", [])),
            ),
        )
        file_names = [f["name"] for f in results["files"]]
        assert any("document" in n.lower() for n in file_names)


class TestSearchEdgeCases:
    def test_no_results(self, seeded_db):
        file_repo = seeded_db["file_repo"]
        root_id = seeded_db["root_id"]
        results = {"folders": [], "files": []}
        file_repo.search_db_items(
            "zzzznonexistent",
            root_id,
            lambda batch: (
                results["folders"].extend(batch.get("folders", [])),
                results["files"].extend(batch.get("files", [])),
            ),
        )
        assert len(results["folders"]) == 0
        assert len(results["files"]) == 0

    def test_fts_special_char_escaped(self, seeded_db):
        file_repo = seeded_db["file_repo"]
        root_id = seeded_db["root_id"]
        results = {"folders": [], "files": []}
        file_repo.search_db_items(
            'test "quoted"',
            root_id,
            lambda batch: (
                results["folders"].extend(batch.get("folders", [])),
                results["files"].extend(batch.get("files", [])),
            ),
        )
        assert isinstance(results["files"], list)

    def test_folders_and_files_in_results(self, seeded_db):
        file_repo = seeded_db["file_repo"]
        root_id = seeded_db["root_id"]
        results = {"folders": [], "files": []}
        file_repo.search_db_items(
            "document",
            root_id,
            lambda batch: (
                results["folders"].extend(batch.get("folders", [])),
                results["files"].extend(batch.get("files", [])),
            ),
        )
        has_folder = len(results["folders"]) > 0
        has_file = len(results["files"]) > 0
        assert has_folder or has_file


class TestSearchBatching:
    def test_batch_callback_single_batch(self, seeded_db):
        file_repo = seeded_db["file_repo"]
        root_id = seeded_db["root_id"]
        calls = []
        file_repo.search_db_items("document", root_id, lambda batch: calls.append(batch))
        assert len(calls) >= 1

    def test_batch_callback_at_50(self, seeded_db, in_memory_db):
        file_repo = seeded_db["file_repo"]
        root_id = seeded_db["root_id"]
        seeded_db["folder_repo"]

        for i in range(55):
            file_repo.add_file(
                folder_id=root_id,
                name=f"bulk_doc_{i}.txt",
                modif_date_ts=time.time(),
                file_hash=f"hash_bulk_{i}",
                size=100,
            )
        in_memory_db.main_db.rebuild_search_index()

        calls = []
        file_repo.search_db_items("bulk_doc", root_id, lambda batch: calls.append(batch))
        total_files = sum(len(c.get("files", [])) for c in calls)
        assert total_files == 55


class TestSearchFormattedFields:
    def test_results_contain_formatted_fields(self, seeded_db):
        file_repo = seeded_db["file_repo"]
        root_id = seeded_db["root_id"]
        results = {"folders": [], "files": []}
        file_repo.search_db_items(
            "image",
            root_id,
            lambda batch: (
                results["folders"].extend(batch.get("folders", [])),
                results["files"].extend(batch.get("files", [])),
            ),
        )
        for f in results["files"]:
            assert "size" in f
            assert "modif_date" in f
            assert "raw_size" in f


class TestSearchExcludesTrashAndSystemRoots:
    def test_global_search_excludes_trashed_items_and_root_folders(self, in_memory_db):
        """P0 1.7: Global search must exclude Recycle Bin contents and system root folders."""
        from core_app.core.errors import InvalidOperationError
        from core_app.infrastructure.database.main_db.repositories.trash_repository import TrashRepository

        main_db = in_memory_db.main_db
        folder_repo = FolderRepository(main_db)
        file_repo = FileRepository(main_db)
        trash_repo = TrashRepository(main_db)

        tree = folder_repo.get_folder_tree()
        root_id = next(f["id"] for f in tree if f["parent_id"] is None and f["name"] == "TDrive")
        with main_db.locked_connection() as conn:
            recycle_id = conn.execute(
                "SELECT id FROM folders WHERE parent_id IS NULL AND name = 'Recycle Bin'"
            ).fetchone()["id"]

        trashed_folder_id = folder_repo.add_folder(root_id, "SecretTrashedFolder")
        _, nested_file_id = file_repo.add_file(
            folder_id=trashed_folder_id,
            name="SecretNestedFile.txt",
            modif_date_ts=time.time(),
            file_hash="hash_secret_nested",
            size=256,
        )
        _, direct_trashed_file_id = file_repo.add_file(
            folder_id=root_id,
            name="SecretDirectFile.txt",
            modif_date_ts=time.time(),
            file_hash="hash_secret_direct",
            size=128,
        )

        trash_repo.soft_delete_item(trashed_folder_id, "folder")
        trash_repo.soft_delete_item(direct_trashed_file_id, "file")
        main_db.rebuild_search_index()

        def _collect(term):
            res = {"folders": [], "files": []}
            file_repo.search_db_items(
                term,
                root_id,
                lambda b: (
                    res["folders"].extend(b.get("folders", [])),
                    res["files"].extend(b.get("files", [])),
                ),
            )
            return res

        secret_res = _collect("Secret")
        assert secret_res["folders"] == []
        assert secret_res["files"] == []

        tdrive_res = _collect("TDrive")
        assert all(f["parent_id"] is not None for f in tdrive_res["folders"])

        bin_res = _collect("Recycle")
        assert all(f["parent_id"] is not None for f in bin_res["folders"])

        with pytest.raises(InvalidOperationError):
            trash_repo.soft_delete_item(root_id, "folder")
        with pytest.raises(InvalidOperationError):
            trash_repo.soft_delete_item(recycle_id, "folder")
