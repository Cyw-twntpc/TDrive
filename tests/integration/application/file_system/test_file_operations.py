import pytest
import time
from core_app.core import errors
from core_app.infrastructure.database.main_db.database import DatabaseConnection
from core_app.infrastructure.database.main_db.repositories.folder_repository import FolderRepository
from core_app.infrastructure.database.main_db.repositories.file_repository import FileRepository


class TestFileOperationsBridge:
    @pytest.fixture(autouse=True)
    def setup(self):
        DatabaseConnection._instance = None
        self.db = DatabaseConnection(db_path=":" + "memory:")
        self.folder_repo = FolderRepository(self.db)
        self.file_repo = FileRepository(self.db)

        cursor = self.db._get_conn().cursor()
        cursor.execute("SELECT id FROM folders WHERE name = 'Root'")
        row = cursor.fetchone()
        self.root_id = row["id"] if row else None

        if not self.root_id:
            cursor.execute(
                "INSERT INTO folders (parent_id, name, modif_date, total_size) VALUES (?, ?, ?, ?)",
                (None, "Root", time.time(), 0),
            )
            self.db._get_conn().commit()
            self.root_id = cursor.lastrowid

        self.target_id = self.folder_repo.add_folder(self.root_id, "Target")
        self.sub_id = self.folder_repo.add_folder(self.target_id, "SubFolder")
        self.db._get_conn().commit()

        yield

        DatabaseConnection._instance = None

    def test_move_folder_updates_parent(self):
        new_folder_id = self.folder_repo.add_folder(self.target_id, "MoveMe")
        self.db._get_conn().commit()

        self.folder_repo.move_folder(new_folder_id, self.root_id)
        self.db._get_conn().commit()

        contents = self.folder_repo.get_folder_contents(self.root_id)
        folder_names = [f["name"] for f in contents["folders"]]
        assert "MoveMe" in folder_names

    def test_move_folder_circular_dependency(self):
        with pytest.raises(errors.InvalidOperationError):
            self.folder_repo.move_folder(self.target_id, self.sub_id)

    def test_create_folder_success(self):
        new_id = self.folder_repo.add_folder(self.target_id, "NewFolder")
        self.db._get_conn().commit()

        assert new_id is not None
        contents = self.folder_repo.get_folder_contents(self.target_id)
        names = [f["name"] for f in contents["folders"]]
        assert "NewFolder" in names

    def test_create_folder_already_exists(self):
        with pytest.raises(errors.ItemAlreadyExistsError):
            self.folder_repo.add_folder(self.target_id, "SubFolder")

    def test_rename_folder_success(self):
        self.folder_repo.rename_folder(self.target_id, "RenamedTarget")
        self.db._get_conn().commit()

        contents = self.folder_repo.get_folder_contents(self.root_id)
        names = [f["name"] for f in contents["folders"]]
        assert "RenamedTarget" in names

    def test_rename_folder_collision(self):
        self.folder_repo.add_folder(self.root_id, "Sibling")
        self.db._get_conn().commit()

        with pytest.raises(errors.ItemAlreadyExistsError):
            self.folder_repo.rename_folder(self.target_id, "Sibling")
