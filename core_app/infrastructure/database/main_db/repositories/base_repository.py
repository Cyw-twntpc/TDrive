import sqlite3
import math
from datetime import datetime
import logging

from core_app.core import errors
from core_app.core.settings_manager import get_localized_text

logger = logging.getLogger(__name__)

class BaseRepository:
    def __init__(self, db_connection=None):
        if db_connection is None:
            from core_app.infrastructure.database.main_db.database import DatabaseConnection
            db_connection = DatabaseConnection()
        self.db = db_connection
        self.transaction_logger = self.db.transaction_logger

    @property
    def _db_lock(self):
        return self.db._db_lock

    def _get_conn(self):
        return self.db._get_conn()

    def _execute_write(self, *args, **kwargs):
        return self.db._execute_write(*args, **kwargs)

    def _format_size(self, bytes_num: float | int | None) -> str:
        # Reject bools, non-numeric, non-finite, and non-positive values safely
        if isinstance(bytes_num, bool) or not isinstance(bytes_num, (int, float)):
            return "0 B"
        if not math.isfinite(bytes_num) or bytes_num <= 0:
            return "0 B"
        if bytes_num < 1:
            return "0 B"
        k = 1024
        sizes = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
        i = min(int(math.floor(math.log(bytes_num, k))), len(sizes) - 1)
        if i == 0:
            return f"{bytes_num:.0f} {sizes[i]}"
        return f"{bytes_num / (k ** i):.1f} {sizes[i]}"

    def _get_time_period_labels(self) -> tuple[str, str]:
        """Resolve localized AM/PM labels once per query batch."""
        return (
            get_localized_text("native.time_am", "AM"),
            get_localized_text("native.time_pm", "PM"),
        )

    def _format_timestamp(self, ts: float | None, am_pm: tuple[str, str] | None = None) -> str:
        if ts is None: return "-"
        try:
            dt_obj = datetime.fromtimestamp(ts)
            am_label, pm_label = am_pm if am_pm is not None else self._get_time_period_labels()
            return dt_obj.strftime("%Y/%m/%d %p %I:%M").replace("AM", am_label).replace("PM", pm_label)
        except Exception as e:
            logger.warning("Failed to format timestamp %s: %s", ts, e)
            return "-"

    def _is_valid_item_name(self, name: str) -> bool:
        if not name or name in (".", ".."): return False
        if any(c in name for c in r'\/<>:"|?*'): return False
        return True

    def _check_name_collision(self, cursor: sqlite3.Cursor, folder_id: int, name: str, item_type: str, exclude_id: int | None = None):
        if item_type == 'folder':
            query = "SELECT id FROM folders WHERE parent_id = ? AND name = ?"
        else:
            query = "SELECT id FROM file_folder_map WHERE folder_id = ? AND name = ?"
        
        params = [folder_id, name]
        if exclude_id is not None:
            query += " AND id != ?"
            params.append(exclude_id)

        cursor.execute(query, params)
        if cursor.fetchone():
            if item_type == 'folder':
                msg = get_localized_text(
                    "errors.FOLDER_ALREADY_EXISTS_NAMED",
                    "A folder named '{name}' already exists in this location.",
                ).format(name=name)
            else:
                msg = get_localized_text(
                    "errors.FILE_ALREADY_EXISTS_NAMED",
                    "A file named '{name}' already exists in this location.",
                ).format(name=name)
            raise errors.ItemAlreadyExistsError(msg)

    def _update_folder_size_recursively(self, cursor: sqlite3.Cursor, folder_id: int, size_delta: float):
        current_id: int | None = folder_id
        visited = set()
        while current_id is not None and current_id not in visited:
            visited.add(current_id)
            self._execute_write(cursor, "UPDATE folders SET total_size = total_size + ? WHERE id = ?", (size_delta, current_id), score=0)
            cursor.execute("SELECT parent_id FROM folders WHERE id = ?", (current_id,))
            result = cursor.fetchone()
            current_id = result['parent_id'] if result else None

    def _get_recycle_bin_id(self, cursor: sqlite3.Cursor) -> int:
        cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'Recycle Bin'")
        return cursor.fetchone()['id']

    def _is_folder_in_trash(self, cursor: sqlite3.Cursor, folder_id: int | None) -> bool:
        """Return True if folder_id is Recycle Bin, inside its subtree, or flagged in trash_metadata."""
        if folder_id is None:
            return False
        cursor.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = 'Recycle Bin'")
        bin_row = cursor.fetchone()
        recycle_bin_id = bin_row['id'] if bin_row else None
        visited = set()
        curr_id: int | None = folder_id
        while curr_id is not None:
            if curr_id in visited:
                return False
            if recycle_bin_id is not None and curr_id == recycle_bin_id:
                return True
            visited.add(curr_id)
            cursor.execute(
                "SELECT 1 FROM trash_metadata WHERE item_id = ? AND item_type = 'folder' LIMIT 1",
                (curr_id,),
            )
            if cursor.fetchone() is not None:
                return True
            cursor.execute("SELECT parent_id FROM folders WHERE id = ?", (curr_id,))
            row = cursor.fetchone()
            curr_id = row['parent_id'] if row else None
        return False

    def _is_item_in_trash(self, cursor: sqlite3.Cursor, item_id: int, item_type: str, folder_id: int | None = None) -> bool:
        """Return True if an item is explicitly in trash_metadata or under Recycle Bin."""
        cursor.execute(
            "SELECT 1 FROM trash_metadata WHERE item_id = ? AND item_type = ? LIMIT 1",
            (item_id, item_type),
        )
        if cursor.fetchone() is not None:
            return True
        target_folder = item_id if item_type == 'folder' else folder_id
        return self._is_folder_in_trash(cursor, target_folder)

