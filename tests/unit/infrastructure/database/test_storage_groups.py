"""
Unit tests for storage groups functionality:
- SharedState group attributes and helper methods (get_telegram_group_id, active_telegram_group_id)
- Database Connection storage_groups table creation, indexing, and default data seeding
"""

import pytest
from core_app.core.shared_state import SharedState


class TestSharedStateStorageGroups:
    def test_shared_state_default_group_attributes(self):
        state = SharedState()
        assert state.active_group_index == 1
        assert state.group_id_map == {}
        assert state.current_group_msg_count == 0
        assert state.max_group_messages == 995000

    def test_get_telegram_group_id_strict_validation(self):
        state = SharedState()
        state.group_id = -100111222333

        # group_index <= 0 raises ValueError
        with pytest.raises(ValueError):
            state.get_telegram_group_id(0)
        with pytest.raises(ValueError):
            state.get_telegram_group_id(-1)

        # Missing index raises KeyError
        with pytest.raises(KeyError):
            state.get_telegram_group_id(99)

    def test_get_telegram_group_id_with_group_id_map(self):
        state = SharedState()
        state.group_id = -100111222333
        state.group_id_map = {
            1: -100555555555,
            2: -100666666666,
        }

        # Index <= 0 raises ValueError
        with pytest.raises(ValueError):
            state.get_telegram_group_id(0)

        # Mapped index returns mapped telegram group ID
        assert state.get_telegram_group_id(1) == -100555555555
        assert state.get_telegram_group_id(2) == -100666666666

        # Unmapped index raises KeyError
        with pytest.raises(KeyError):
            state.get_telegram_group_id(3)

        # Active group ID property returns mapped active group ID
        state.active_group_index = 2
        assert state.active_telegram_group_id == -100666666666


class TestStorageGroupsDatabaseTable:
    def test_storage_groups_table_schema_and_indices(self, in_memory_db):
        """Verify storage_groups table exists with correct schema and indices."""
        main_db = in_memory_db["main_db"]
        conn = main_db._get_conn()
        cursor = conn.cursor()

        # Verify columns
        cursor.execute("PRAGMA table_info(storage_groups)")
        columns = {row["name"]: row["type"] for row in cursor.fetchall()}
        assert "group_index" in columns
        assert "telegram_group_id" in columns
        assert "group_name" in columns
        assert "created_at" in columns
        assert "msg_count" in columns
        assert "is_active" in columns

        # Verify indices
        cursor.execute("PRAGMA index_list(storage_groups)")
        index_names = [row["name"] for row in cursor.fetchall()]
        assert "idx_storage_groups_tg_id" in index_names
        assert "idx_storage_groups_active" in index_names

    def test_storage_groups_seeding_with_shared_state(self, in_memory_db):
        """Verify _seed_default_data seeds default storage group when group_id is set."""
        main_db = in_memory_db["main_db"]
        shared_state = SharedState()
        shared_state.group_id = -10099887766
        shared_state.active_group_index = 0

        # Attach shared_state to database connection and run seeding
        main_db.shared_state = shared_state
        main_db._seed_default_data()

        conn = main_db._get_conn()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM storage_groups WHERE telegram_group_id = ?", (-10099887766,))
        row = cursor.fetchone()
        assert row is not None
        assert row["telegram_group_id"] == -10099887766
        assert row["is_active"] == 1
        assert row["group_name"] == "Default Storage Group"

    def test_storage_groups_crud(self, in_memory_db):
        """Verify standard CRUD operations on storage_groups table."""
        main_db = in_memory_db["main_db"]
        conn = main_db._get_conn()
        cursor = conn.cursor()

        # Create
        cursor.execute(
            "INSERT INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) VALUES (?, ?, ?, ?, ?, ?)",
            (1, -1001111, "Group 1", "2026-07-24 12:00:00", 150, 1),
        )
        cursor.execute(
            "INSERT INTO storage_groups (group_index, telegram_group_id, group_name, created_at, msg_count, is_active) VALUES (?, ?, ?, ?, ?, ?)",
            (2, -1002222, "Group 2", "2026-07-24 12:05:00", 0, 0),
        )
        conn.commit()

        # Read
        cursor.execute("SELECT COUNT(*) as cnt FROM storage_groups")
        assert cursor.fetchone()["cnt"] == 2

        # Update
        cursor.execute("UPDATE storage_groups SET msg_count = msg_count + 1 WHERE group_index = 1")
        conn.commit()
        cursor.execute("SELECT msg_count FROM storage_groups WHERE group_index = 1")
        assert cursor.fetchone()["msg_count"] == 151

        # Delete
        cursor.execute("DELETE FROM storage_groups WHERE group_index = 2")
        conn.commit()
        cursor.execute("SELECT COUNT(*) as cnt FROM storage_groups")
        assert cursor.fetchone()["cnt"] == 1
