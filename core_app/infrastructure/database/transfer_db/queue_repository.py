import json
import time
import logging
from typing import Dict, Any, List, Optional
from .transfer_database import TransferDatabaseConnection

logger = logging.getLogger(__name__)

class QueueRepository:
    def __init__(self, db: TransferDatabaseConnection):
        self.db = db

    def _call_with_repair(self, op):
        """Run a DB operation and retry once after coordinated corruption repair."""
        try:
            return op()
        except Exception as exc:
            if not self.db.is_corruption_error(exc):
                raise
            handler = getattr(self.db, "handle_corruption", None)
            repaired = handler(exc) if callable(handler) else False
            if not repaired:
                raise
            return op()

    def add_created_artifact(self, task_id: str, artifact_type: str, db_id: int):
        with self.db.locked_connection() as conn:
            try:
                with conn:
                    conn.execute('\n                INSERT INTO created_artifacts (task_id, artifact_type, db_id, created_at)\n                VALUES (?, ?, ?, ?)\n                ', (task_id, artifact_type, db_id, time.time()))
            except Exception as e:
                logger.error(f'Error adding created artifact: {e}')

    def get_created_artifacts(self, task_id: str) -> List[Dict[str, Any]]:
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT * FROM created_artifacts WHERE task_id = ? ORDER BY id DESC', (task_id,))
            return [dict(row) for row in cursor.fetchall()]

    def get_all_created_artifacts_grouped(self) -> Dict[str, List[Dict[str, Any]]]:
        """Fetch all created_artifacts in one query grouped by task_id."""
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT * FROM created_artifacts ORDER BY id DESC')
            for row in cursor.fetchall():
                item = dict(row)
                grouped.setdefault(item['task_id'], []).append(item)
        return grouped

    def update_sub_task_stage(self, sub_task_id: str, stage: str):
        with self.db.locked_connection() as conn:
            with conn:
                conn.execute('UPDATE sub_tasks SET stage = ? WHERE sub_task_id = ?', (stage, sub_task_id))

    def add_task_thumbnail(self, task_id: str, folder_id: int, file_id: int, thumb_blob: bytes):
        def _op():
            with self.db.locked_connection() as conn:
                with conn:
                    conn.execute(
                        '\n                INSERT INTO task_thumbnails (task_id, target_folder_id, file_id, thumbnail_blob)\n                VALUES (?, ?, ?, ?)\n                ',
                        (task_id, folder_id, file_id, thumb_blob),
                    )
        try:
            self._call_with_repair(_op)
        except Exception as e:
            logger.error(f'Error adding task thumbnail: {e}')

    def get_task_thumbnails(self, task_id: str) -> List[Dict[str, Any]]:
        def _op():
            with self.db.locked_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    'SELECT task_id, target_folder_id, file_id, thumbnail_blob FROM task_thumbnails WHERE task_id = ?',
                    (task_id,),
                )
                return [dict(row) for row in cursor.fetchall()]
        return self._call_with_repair(_op)

    def delete_task_thumbnails(self, task_id: str):
        def _op():
            with self.db.locked_connection() as conn:
                with conn:
                    conn.execute('DELETE FROM task_thumbnails WHERE task_id = ?', (task_id,))
        self._call_with_repair(_op)

    def get_all_task_thumbnails(self) -> List[Dict[str, Any]]:
        """Return all pending thumbnail blobs persisted in task_thumbnails ordered by row ID."""
        def _op():
            with self.db.locked_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    'SELECT id, task_id, target_folder_id, file_id, thumbnail_blob FROM task_thumbnails ORDER BY id'
                )
                return [dict(row) for row in cursor.fetchall()]
        return self._call_with_repair(_op)

    def delete_task_thumbnails_by_ids(self, row_ids: List[int]) -> None:
        """Delete specific task_thumbnails rows by primary key in safe SQLite batches."""
        clean_ids = [int(rid) for rid in row_ids if rid is not None]
        if not clean_ids:
            return
        def _op():
            with self.db.locked_connection() as conn:
                with conn:
                    for i in range(0, len(clean_ids), 900):
                        batch = clean_ids[i:i + 900]
                        placeholders = ','.join('?' for _ in batch)
                        conn.execute(f'DELETE FROM task_thumbnails WHERE id IN ({placeholders})', batch)
        self._call_with_repair(_op)

    def get_traffic_by_date(self, date_str: str) -> int:
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT bytes FROM traffic_stats WHERE date = ?', (date_str,))
            row = cursor.fetchone()
            return row['bytes'] if row else 0

    def update_traffic(self, date_str: str, bytes_delta: int):
        with self.db.locked_connection() as conn:
            with conn:
                conn.execute('\n                INSERT INTO traffic_stats (date, bytes) VALUES (?, ?)\n                ON CONFLICT(date) DO UPDATE SET bytes = bytes + excluded.bytes\n                ', (date_str, bytes_delta))

    def create_main_task(self, task_data: Dict[str, Any]):
        with self.db.locked_connection() as conn:
            try:
                with conn:
                    conn.execute('\n                INSERT INTO main_tasks (\n                    task_id, type, is_folder, status, total_size, \n                    created_at, updated_at, local_path, remote_id, error_message\n                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)\n                ', (task_data['task_id'], task_data['type'], 1 if task_data.get('is_folder') else 0, task_data.get('status', 'queued'), task_data.get('total_size', 0), task_data.get('created_at'), task_data.get('updated_at'), task_data.get('local_path'), task_data.get('remote_id'), task_data.get('error_message', '')))
            except Exception as e:
                logger.error(f"Error creating main task {task_data.get('task_id')}: {e}")

    def create_sub_tasks_bulk(self, sub_tasks: List[Dict[str, Any]]):
        if not sub_tasks:
            return
        with self.db.locked_connection() as conn:
            try:
                with conn:
                    conn.executemany('\n                INSERT INTO sub_tasks (\n                    sub_task_id, main_task_id, status, local_path, \n                    remote_id, total_size, file_hash, file_details_json\n                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)\n                ', [(st['sub_task_id'], st['main_task_id'], st.get('status', 'queued'), st['local_path'], st.get('remote_id'), st.get('total_size', 0), st.get('file_hash'), json.dumps(st.get('file_details')) if st.get('file_details') else None) for st in sub_tasks])
            except Exception as e:
                logger.error(f'Error creating sub tasks: {e}')

    def update_main_task_status(
        self,
        task_id: str,
        status: str,
        updated_at: float,
        error_msg: Optional[str] = None,
        error_code: Optional[str] = None,
    ):
        """Update main task status, timestamp, and optional error message/code."""
        # Support both error_msg and error_code callers while storing in error_message.
        resolved_error = error_msg if error_msg is not None else error_code
        with self.db.locked_connection() as conn:
            with conn:
                query = 'UPDATE main_tasks SET status = ?, updated_at = ?'
                params = [status, updated_at]
                if resolved_error is not None:
                    query += ', error_message = ?'
                    params.append(resolved_error)
                query += ' WHERE task_id = ?'
                params.append(task_id)
                conn.execute(query, params)

    def update_main_task_total_size(self, task_id: str, new_size: int):
        with self.db.locked_connection() as conn:
            with conn:
                conn.execute('UPDATE main_tasks SET total_size = ? WHERE task_id = ?', (new_size, task_id))

    def update_task_local_path(self, task_id: str, local_path: str, total_size: Optional[int] = None) -> None:
        """Persist final resolved local output path (and optional byte size) on main and primary sub task."""
        with self.db.locked_connection() as conn:
            with conn:
                if total_size is not None and int(total_size) >= 0:
                    conn.execute(
                        'UPDATE main_tasks SET local_path = ?, total_size = ? WHERE task_id = ?',
                        (str(local_path), int(total_size), task_id),
                    )
                    conn.execute(
                        'UPDATE sub_tasks SET local_path = ?, total_size = ? WHERE sub_task_id = ?',
                        (str(local_path), int(total_size), task_id),
                    )
                else:
                    conn.execute(
                        'UPDATE main_tasks SET local_path = ? WHERE task_id = ?',
                        (str(local_path), task_id),
                    )
                    conn.execute(
                        'UPDATE sub_tasks SET local_path = ? WHERE sub_task_id = ?',
                        (str(local_path), task_id),
                    )

    def update_sub_task_status(self, sub_task_id: str, status: str):
        def _op():
            with self.db.locked_connection() as conn:
                with conn:
                    conn.execute('UPDATE sub_tasks SET status = ? WHERE sub_task_id = ?', (status, sub_task_id))
        self._call_with_repair(_op)

    def mark_task_transferring(self, main_task_id: str, sub_task_id: str, updated_at: float) -> None:
        """Atomically promote queued/pending main and sub tasks to transferring without overwriting terminal states."""
        with self.db.locked_connection() as conn:
            with conn:
                conn.execute(
                    """
                    UPDATE main_tasks
                    SET status = 'transferring', updated_at = ?
                    WHERE task_id = ? AND status IN ('queued', 'pending')
                    """,
                    (updated_at, main_task_id),
                )
                conn.execute(
                    """
                    UPDATE sub_tasks
                    SET status = 'transferring'
                    WHERE sub_task_id = ? AND status IN ('queued', 'pending')
                    """,
                    (sub_task_id,),
                )

    def complete_sub_task(self, main_task_id: str, sub_task_id: str, updated_at: float):
        """Atomically mark a sub-task completed and update its parent main_task row in one transaction."""
        with self.db.locked_connection() as conn:
            with conn:
                conn.execute("UPDATE sub_tasks SET status = 'completed' WHERE sub_task_id = ?", (sub_task_id,))
                if main_task_id == sub_task_id:
                    conn.execute(
                        "UPDATE main_tasks SET status = 'completed', updated_at = ? WHERE task_id = ?",
                        (updated_at, main_task_id),
                    )
                else:
                    cursor = conn.cursor()
                    cursor.execute('SELECT status FROM main_tasks WHERE task_id = ?', (main_task_id,))
                    row = cursor.fetchone()
                    next_status = (row['status'] if row else None) or 'transferring'
                    conn.execute(
                        'UPDATE main_tasks SET status = ?, updated_at = ? WHERE task_id = ?',
                        (next_status, updated_at, main_task_id),
                    )

    def update_sub_task_hash(self, sub_task_id: str, file_hash: str):
        with self.db.locked_connection() as conn:
            with conn:
                conn.execute('UPDATE sub_tasks SET file_hash = ? WHERE sub_task_id = ?', (file_hash, sub_task_id))

    def set_preview_msg_id(self, sub_task_id: str, msg_id: int):
        with self.db.locked_connection() as conn:
            with conn:
                conn.execute('UPDATE sub_tasks SET preview_msg_id = ? WHERE sub_task_id = ?', (msg_id, sub_task_id))

    def add_progress_part(
        self, sub_task_id: str, part_num: int, message_id: Optional[int] = None, part_hash: Optional[str] = None
    ):
        with self.db.locked_connection() as conn:
            with conn:
                conn.execute('\n                INSERT OR REPLACE INTO task_progress (sub_task_id, part_num, message_id, part_hash)\n                VALUES (?, ?, ?, ?)\n                ', (sub_task_id, part_num, message_id, part_hash))

    def record_progress_part(
        self,
        main_task_id: str,
        sub_task_id: str,
        part_num: int,
        updated_at: float,
        message_id: Optional[int] = None,
        part_hash: Optional[str] = None,
    ):
        """Atomically record a chunk part while ensuring terminal or paused statuses never regress."""
        def _op():
            with self.db.locked_connection() as conn:
                with conn:
                    conn.execute(
                        'INSERT OR REPLACE INTO task_progress (sub_task_id, part_num, message_id, part_hash) VALUES (?, ?, ?, ?)',
                        (sub_task_id, part_num, message_id, part_hash),
                    )
                    conn.execute(
                        """
                        UPDATE main_tasks
                        SET status = CASE WHEN status = 'queued' THEN 'transferring' ELSE status END,
                            updated_at = ?
                        WHERE task_id = ? AND status NOT IN ('completed', 'failed', 'cancelled', 'paused')
                        """,
                        (updated_at, main_task_id),
                    )
                    conn.execute(
                        "UPDATE sub_tasks SET status = 'transferring' WHERE sub_task_id = ? AND status IN ('queued', 'pending')",
                        (sub_task_id,),
                    )
        self._call_with_repair(_op)

    def record_progress_parts_batch(
        self,
        entries: List[tuple[str, str, int, float, Optional[int], Optional[str]]],
    ) -> None:
        """Atomically record a batch of chunk progress parts in a single SQLite transaction."""
        if not entries:
            return

        def _op():
            progress_rows = [
                (sub_task_id, part_num, message_id, part_hash)
                for _main_task_id, sub_task_id, part_num, _updated_at, message_id, part_hash in entries
            ]
            main_updates: Dict[str, float] = {}
            sub_ids: set[str] = set()
            for main_task_id, sub_task_id, _part_num, updated_at, _message_id, _part_hash in entries:
                prev_ts = main_updates.get(main_task_id)
                if prev_ts is None or updated_at > prev_ts:
                    main_updates[main_task_id] = updated_at
                sub_ids.add(sub_task_id)

            with self.db.locked_connection() as conn:
                with conn:
                    conn.executemany(
                        'INSERT OR REPLACE INTO task_progress (sub_task_id, part_num, message_id, part_hash) VALUES (?, ?, ?, ?)',
                        progress_rows,
                    )
                    conn.executemany(
                        """
                        UPDATE main_tasks
                        SET status = CASE WHEN status = 'queued' THEN 'transferring' ELSE status END,
                            updated_at = ?
                        WHERE task_id = ? AND status NOT IN ('completed', 'failed', 'cancelled', 'paused')
                        """,
                        [(ts, main_task_id) for main_task_id, ts in main_updates.items()],
                    )
                    conn.executemany(
                        "UPDATE sub_tasks SET status = 'transferring' WHERE sub_task_id = ? AND status IN ('queued', 'pending')",
                        [(sub_task_id,) for sub_task_id in sub_ids],
                    )

        self._call_with_repair(_op)

    def clear_progress_parts(self, sub_task_id: str) -> None:
        """Delete persisted chunk progress rows for sub_task_id when partial data must be reset."""
        with self.db.locked_connection() as conn:
            with conn:
                conn.execute('DELETE FROM task_progress WHERE sub_task_id = ?', (sub_task_id,))

    def get_completed_parts_details(self, sub_task_id: str) -> List[List[Any]]:
        """Return ordered [part_num, message_id, part_hash] entries persisted for a sub-task."""
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                'SELECT part_num, message_id, part_hash FROM task_progress WHERE sub_task_id = ? ORDER BY part_num',
                (sub_task_id,),
            )
            return [[row['part_num'], row['message_id'], row['part_hash']] for row in cursor.fetchall()]

    def delete_task(self, task_id: str):
        with self.db.locked_connection() as conn:
            with conn:
                conn.execute('DELETE FROM main_tasks WHERE task_id = ?', (task_id,))

    def get_main_task_status(self, task_id: str) -> Optional[str]:
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT status FROM main_tasks WHERE task_id = ?', (task_id,))
            row = cursor.fetchone()
            return row['status'] if row else None

    def get_sub_task_status(self, sub_task_id: str) -> Optional[str]:
        """Fetch a single sub-task status without loading the full parent task."""
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT status FROM sub_tasks WHERE sub_task_id = ?', (sub_task_id,))
            row = cursor.fetchone()
            return row['status'] if row else None

    def get_sub_task_file_details(self, sub_task_id: str) -> Optional[dict]:
        """Fetch and decode file_details_json for a single sub-task."""
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('SELECT file_details_json FROM sub_tasks WHERE sub_task_id = ?', (sub_task_id,))
            row = cursor.fetchone()
        if row and row['file_details_json']:
            return json.loads(row['file_details_json'])
        return None

    def get_all_tasks(self) -> Dict[str, Dict[str, Any]]:
        def _op() -> Dict[str, Dict[str, Any]]:
            result: Dict[str, Dict[str, Any]] = {'uploads': {}, 'downloads': {}}
            with self.db.locked_connection() as conn:
                cursor = conn.cursor()
                cursor.execute('SELECT * FROM main_tasks')
                main_rows = cursor.fetchall()
                if not main_rows:
                    return result
                tasks_map = {}
                for row in main_rows:
                    task = dict(row)
                    task['is_folder'] = bool(task['is_folder'])
                    is_upload_like = task['type'] in ('upload', 'web_ingest')
                    task_data = {'task_id': task['task_id'], 'type': task['type'], 'is_folder': task['is_folder'], 'status': task['status'], 'total_size': task['total_size'], 'created_at': task['created_at'], 'updated_at': task['updated_at'], 'error_message': task['error_message'], 'file_path': task['local_path'] if is_upload_like else None, 'parent_id': task['remote_id'] if is_upload_like else None, 'save_path': task['local_path'] if task['type'] == 'download' else None, 'db_id': task['remote_id'] if task['type'] == 'download' else None, 'child_tasks': {}}
                    if not task['is_folder']:
                        task_data.update({'file_hash': None, 'transferred_parts': [], 'split_files_info': [], 'file_details': None})
                    target_dict = result['uploads'] if is_upload_like else result['downloads']
                    target_dict[task['task_id']] = task_data
                    tasks_map[task['task_id']] = task_data
                cursor.execute('SELECT * FROM sub_tasks')
                sub_rows = cursor.fetchall()
                sub_tasks_map = {}
                for row in sub_rows:
                    st = dict(row)
                    main_id = st['main_task_id']
                    if main_id not in tasks_map:
                        continue
                    main_task = tasks_map[main_id]
                    is_upload_like = main_task['type'] in ('upload', 'web_ingest')
                    sub_data = {'status': st['status'], 'file_path': st['local_path'], 'save_path': st['local_path'], 'parent_id': st['remote_id'], 'db_id': st['remote_id'], 'total_size': st['total_size'], 'preview_msg_id': st.get('preview_msg_id'), 'stage': st.get('stage'), 'transferred_parts': []}
                    if is_upload_like:
                        sub_data['file_hash'] = st['file_hash']
                        sub_data['split_files_info'] = []
                    if st.get('file_details_json'):
                        sub_data['file_details'] = json.loads(st['file_details_json'])
                    if main_task['is_folder']:
                        main_task['child_tasks'][st['sub_task_id']] = sub_data
                        sub_tasks_map[st['sub_task_id']] = sub_data
                    else:
                        # Ignore helper child sub-tasks (_enc_, _ch_, _srt_) so they never overwrite primary metadata.
                        is_primary = st['sub_task_id'] == main_id
                        if is_primary:
                            if is_upload_like:
                                main_task['file_hash'] = sub_data['file_hash']
                                main_task['file_details'] = sub_data.get('file_details')
                                main_task['stage'] = sub_data.get('stage')
                            elif main_task['type'] == 'download':
                                main_task['file_details'] = sub_data.get('file_details')
                            sub_tasks_map[st['sub_task_id']] = main_task
                # Route local-destination web_ingest / tg_local tasks into the Downloads bucket.
                for tid, tdata in list(result['uploads'].items()):
                    details = tdata.get('file_details')
                    if tdata.get('type') == 'web_ingest' and isinstance(details, dict) and details.get('save_mode') == 'local':
                        tdata['save_path'] = tdata.get('file_path')
                        result['downloads'][tid] = result['uploads'].pop(tid)
                cursor.execute('SELECT * FROM task_progress ORDER BY sub_task_id, part_num')
                for row in cursor.fetchall():
                    sub_id = row['sub_task_id']
                    if sub_id not in sub_tasks_map:
                        continue
                    target = sub_tasks_map[sub_id]
                    target['transferred_parts'].append(row['part_num'])
                    if 'split_files_info' in target and row['message_id']:
                        target['split_files_info'].append([row['part_num'], row['message_id'], row['part_hash']])
            return result
        try:
            return self._call_with_repair(_op)
        except Exception as e:
            logger.error(f'Error loading tasks from DB: {e}')
            return {'uploads': {}, 'downloads': {}}

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        with self.db.locked_connection() as conn:
            try:
                cursor = conn.cursor()
                cursor.execute('SELECT * FROM main_tasks WHERE task_id = ?', (task_id,))
                main_row = cursor.fetchone()
                if not main_row:
                    return None
                main_task = dict(main_row)
                is_folder = bool(main_task['is_folder'])
                task_type = main_task['type']
                is_upload_like = task_type in ('upload', 'web_ingest')
                task_data = {'task_id': main_task['task_id'], 'type': task_type, 'is_folder': is_folder, 'status': main_task['status'], 'total_size': main_task['total_size'], 'created_at': main_task['created_at'], 'updated_at': main_task['updated_at'], 'error_message': main_task['error_message'], 'file_path': main_task['local_path'] if is_upload_like else None, 'parent_id': main_task['remote_id'] if is_upload_like else None, 'save_path': main_task['local_path'] if task_type == 'download' else None, 'db_id': main_task['remote_id'] if task_type == 'download' else None, 'child_tasks': {}}
                if not is_folder:
                    task_data.update({'file_hash': None, 'transferred_parts': [], 'split_files_info': [], 'file_details': None})
                cursor.execute('SELECT * FROM sub_tasks WHERE main_task_id = ?', (task_id,))
                sub_tasks_refs = {}
                for s_row in cursor.fetchall():
                    st = dict(s_row)
                    sub_id = st['sub_task_id']
                    sub_data = {'status': st['status'], 'file_path': st['local_path'], 'save_path': st['local_path'], 'parent_id': st['remote_id'], 'db_id': st['remote_id'], 'total_size': st['total_size'], 'preview_msg_id': st.get('preview_msg_id'), 'stage': st.get('stage'), 'transferred_parts': []}
                    if is_upload_like:
                        sub_data['file_hash'] = st['file_hash']
                        sub_data['split_files_info'] = []
                    if st.get('file_details_json'):
                        sub_data['file_details'] = json.loads(st['file_details_json'])
                    if is_folder:
                        task_data['child_tasks'][sub_id] = sub_data
                        sub_tasks_refs[sub_id] = sub_data
                    else:
                        if sub_id == task_id:
                            if is_upload_like:
                                task_data['file_hash'] = sub_data['file_hash']
                                task_data['stage'] = sub_data.get('stage')
                            task_data['file_details'] = sub_data.get('file_details')
                            sub_tasks_refs[sub_id] = task_data
                if (
                    task_data.get('type') == 'web_ingest'
                    and isinstance(task_data.get('file_details'), dict)
                    and task_data['file_details'].get('save_mode') == 'local'
                ):
                    task_data['save_path'] = main_task['local_path']
                cursor.execute('\n                SELECT p.* FROM task_progress p\n                JOIN sub_tasks s ON p.sub_task_id = s.sub_task_id\n                WHERE s.main_task_id = ?\n                ORDER BY p.part_num\n            ', (task_id,))
                for p_row in cursor.fetchall():
                    sid = p_row['sub_task_id']
                    if sid in sub_tasks_refs:
                        target = sub_tasks_refs[sid]
                        target['transferred_parts'].append(p_row['part_num'])
                        if 'split_files_info' in target and p_row['message_id']:
                            target['split_files_info'].append([p_row['part_num'], p_row['message_id'], p_row['part_hash']])
                return task_data
            except Exception as e:
                logger.error(f'Error fetching task {task_id}: {e}')
                return None

    def reset_zombie_tasks(self):
        from core_app.migrations import repair_v230_stalled_transfer_queue

        with self.db.locked_connection() as conn:
            with conn:
                return repair_v230_stalled_transfer_queue(conn.cursor())

    def get_active_uploads(self, parent_id: int) -> List[Dict[str, Any]]:
        def _op() -> List[Dict[str, Any]]:
            with self.db.locked_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "\n                SELECT sub_task_id as task_id, local_path, total_size \n                FROM sub_tasks \n                WHERE remote_id = ? AND status = 'transferring'\n            ",
                    (parent_id,),
                )
                return [dict(row) for row in cursor.fetchall()]
        try:
            return self._call_with_repair(_op)
        except Exception as e:
            logger.error(f'Error getting active uploads for folder {parent_id}: {e}')
            return []

    def pause_active_sub_tasks(self, main_task_id: str):
        with self.db.locked_connection() as conn:
            try:
                with conn:
                    conn.execute(
                        "UPDATE sub_tasks SET status = 'paused' WHERE main_task_id = ? AND status IN ('transferring', 'queued', 'pending')",
                        (main_task_id,),
                    )
            except Exception as e:
                logger.error(f'Error pausing sub-tasks for {main_task_id}: {e}')

    def update_sub_task_details(self, sub_task_id: str, file_details: Dict[str, Any]) -> None:
        """Persist updated file_details_json metadata (e.g., stream Range resume state) for a sub-task."""
        payload = json.dumps(file_details) if file_details is not None else None
        with self.db.locked_connection() as conn:
            with conn:
                conn.execute(
                    'UPDATE sub_tasks SET file_details_json = ? WHERE sub_task_id = ?',
                    (payload, sub_task_id),
                )

    def add_ingest_history(
        self,
        normalized_url: str,
        file_hash: Optional[str],
        file_name: str,
        target_folder_id: int,
        created_at: Optional[float] = None,
    ) -> int:
        """Record a completed ingest source URL for persistent duplicate-URL prompts."""
        ts = float(created_at) if created_at is not None else time.time()
        with self.db.locked_connection() as conn:
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO ingest_history (normalized_url, file_hash, file_name, target_folder_id, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (str(normalized_url), file_hash, str(file_name), int(target_folder_id), ts),
                )
                return int(cursor.lastrowid)

    def find_ingest_history_by_url(self, normalized_url: str) -> List[Dict[str, Any]]:
        """Look up historical ingest entries for a normalized URL, newest first."""
        if not normalized_url:
            return []
        with self.db.locked_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                'SELECT * FROM ingest_history WHERE normalized_url = ? ORDER BY created_at DESC, id DESC',
                (str(normalized_url),),
            )
            return [dict(row) for row in cursor.fetchall()]

    def delete_ingest_history_by_hash(self, file_hash: str) -> int:
        """Delete ingest_history rows associated with a permanently deleted file_hash."""
        if not file_hash:
            return 0
        with self.db.locked_connection() as conn:
            with conn:
                cursor = conn.execute(
                    'DELETE FROM ingest_history WHERE file_hash = ?',
                    (str(file_hash),),
                )
                return int(cursor.rowcount or 0)

