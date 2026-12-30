"""Packaging, tree traversal, and image formatting helpers for TDrive sharing."""

import base64
import io
import logging
import re
import sqlite3
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Set, Tuple

from core_app.infrastructure.database.main_db.database import DatabaseConnection, FOLDER_TYPE_SHARED_ROOT

logger = logging.getLogger(__name__)

_INVALID_FILENAME_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def sanitize_folder_segment(name: str, fallback: str = "User") -> str:
    """Sanitize a display name so it is valid as part of a TDrive/Windows folder name."""
    if not isinstance(name, str):
        return fallback
    cleaned = _INVALID_FILENAME_CHARS_RE.sub("_", name).strip().strip(".")
    return cleaned[:64] if cleaned else fallback


def build_import_folder_name(sharer_name: str, timestamp: Optional[float] = None) -> str:
    """Build the receiver subfolder name formatted as 'YYYY-MM-DD HH-MM-SS-<sharer>'."""
    ts = timestamp if timestamp is not None else time.time()
    dt_str = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H-%M-%S")
    safe_sharer = sanitize_folder_segment(sharer_name)
    return f"{dt_str}-{safe_sharer}"


def build_auto_share_title(root_items: List[Dict[str, Any]]) -> str:
    """Generate a concise display title from the shared root items."""
    if not root_items:
        return "Share"
    first_name = str(root_items[0].get("name") or "Share")
    if len(root_items) == 1:
        return first_name
    return f"{first_name} (+{len(root_items) - 1})"


def compress_avatar_bytes(raw_bytes: bytes, size: int = 64) -> Optional[str]:
    """Center-crop and resize a Telegram profile photo into a compact JPEG base64 string."""
    if not raw_bytes:
        return None
    from PIL import Image
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            rgb_img = img.convert("RGB")
            width, height = rgb_img.size
            min_side = min(width, height)
            left = (width - min_side) // 2
            top = (height - min_side) // 2
            cropped = rgb_img.crop((left, top, left + min_side, top + min_side))
            resized = cropped.resize((size, size), Image.Resampling.LANCZOS)
            out_buf = io.BytesIO()
            resized.save(out_buf, format="JPEG", quality=75, optimize=True)
            return base64.b64encode(out_buf.getvalue()).decode("ascii")
    except Exception as exc:
        logger.warning(f"Failed to compress sharer avatar: {exc}")
        return None


def _collect_folder_children(
    cursor,
    folder_id: int,
    visited_folders: Set[int],
    unique_files: Dict[str, Dict[str, Any]],
    counters: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Recursively collect child folders and files for a folder_id."""
    if folder_id in visited_folders:
        return []
    visited_folders.add(folder_id)

    children: List[Dict[str, Any]] = []
    cursor.execute(
        "SELECT id, name, COALESCE(folder_type, 'normal') as folder_type "
        "FROM folders WHERE parent_id = ? ORDER BY name COLLATE NOCASE",
        (folder_id,),
    )
    subfolders = cursor.fetchall()
    for sub in subfolders:
        if sub["folder_type"] == FOLDER_TYPE_SHARED_ROOT or sub["name"] == "Recycle Bin":
            continue
        counters["folder_count"] += 1
        sub_children = _collect_folder_children(cursor, sub["id"], visited_folders, unique_files, counters)
        children.append({
            "type": "folder",
            "name": sub["name"],
            "children": sub_children,
        })

    cursor.execute(
        """
        SELECT m.id as map_id, m.folder_id, m.name, m.modif_date,
               f.id as file_id, f.hash, f.size, f.map_msg_id,
               f.preview_msg_id, f.preview_hash, f.has_thumb, f.thumb_src_folder_id,
               f.forward_key
        FROM file_folder_map m
        JOIN files f ON m.file_id = f.id
        WHERE m.folder_id = ?
        ORDER BY m.name COLLATE NOCASE
        """,
        (folder_id,),
    )
    for row in cursor.fetchall():
        file_node = _register_file_row(row, unique_files, counters)
        if file_node is not None:
            children.append(file_node)

    return children


def _register_file_row(
    row,
    unique_files: Dict[str, Dict[str, Any]],
    counters: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Record file metadata into unique_files and return its package tree node."""
    forward_key = row["forward_key"] if "forward_key" in row.keys() else None
    if not row["hash"] or (not row["map_msg_id"] and not forward_key):
        logger.warning(f"Skipping incomplete file without map_msg_id/forward_key or hash: {row['name']}")
        return None

    fhash = str(row["hash"])
    fsize = float(row["size"] or 0)
    counters["file_count"] += 1
    counters["total_size"] += fsize

    if fhash not in unique_files:
        unique_files[fhash] = {
            "file_id": row["file_id"],
            "size": fsize,
            "map_msg_id": row["map_msg_id"],
            "preview_msg_id": row["preview_msg_id"],
            "preview_hash": row["preview_hash"],
            "has_thumb": bool(row["has_thumb"]),
            "thumb_src_folder_id": row["thumb_src_folder_id"],
            "folder_id": row["folder_id"],
            "forward_key": forward_key,
            "is_forwarded_native": bool(forward_key),
        }

    return {
        "type": "file",
        "name": row["name"],
        "hash": fhash,
        "size": fsize,
        "modif_date": row["modif_date"] or time.time(),
    }


def _has_ancestor_in(folder_id: Optional[int], selected_folders: Set[int], parent_map: Dict[int, Optional[int]], *, include_self: bool = True) -> bool:
    """Return True if folder_id (when include_self=True) or any ancestor is present in selected_folders."""
    curr = folder_id if include_self else parent_map.get(folder_id) if folder_id is not None else None
    seen: Set[int] = set()
    while curr is not None and curr not in seen:
        if curr in selected_folders:
            return True
        seen.add(curr)
        curr = parent_map.get(curr)
    return False


def collect_selection_tree(
    main_db: DatabaseConnection,
    items: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Collect nested tree, deduplicated file map, and aggregate stats for selected items."""
    root_items: List[Dict[str, Any]] = []
    unique_files: Dict[str, Dict[str, Any]] = {}
    counters: Dict[str, Any] = {"item_count": 0, "folder_count": 0, "file_count": 0, "total_size": 0.0}
    visited_folders: Set[int] = set()
    seen_roots: Set[Tuple[str, int]] = set()
    normalized_items: List[Tuple[str, int]] = []
    selected_folder_ids: Set[int] = set()

    for item in items or []:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        raw_item_id = item.get("id")
        if raw_item_id is None:
            logger.debug("Skipping share item with invalid id %r: missing id", raw_item_id)
            continue
        try:
            item_id = int(raw_item_id)
        except (TypeError, ValueError) as exc:
            logger.debug("Skipping share item with invalid id %r: %s", raw_item_id, exc)
            continue
        if item_type not in ("folder", "file") or (item_type, item_id) in seen_roots:
            continue
        seen_roots.add((item_type, item_id))
        normalized_items.append((item_type, item_id))
        if item_type == "folder":
            selected_folder_ids.add(item_id)

    with main_db.locked_connection() as conn:
        cursor = conn.cursor()
        parent_map: Dict[int, Optional[int]] = {}
        blocked_roots: Set[int] = set()
        trashed_folder_ids: Set[int] = set()
        trashed_file_ids: Set[int] = set()

        cursor.execute("SELECT id, parent_id, name, COALESCE(folder_type, 'normal') as folder_type FROM folders")
        for f in cursor.fetchall():
            fid = f["id"]
            parent_map[fid] = f["parent_id"]
            if f["folder_type"] == FOLDER_TYPE_SHARED_ROOT or f["name"] == "Recycle Bin":
                blocked_roots.add(fid)
                selected_folder_ids.discard(fid)

        try:
            cursor.execute("SELECT item_id, item_type FROM trash_metadata")
            for tr in cursor.fetchall():
                if tr["item_type"] == "folder":
                    trashed_folder_ids.add(int(tr["item_id"]))
                elif tr["item_type"] == "file":
                    trashed_file_ids.add(int(tr["item_id"]))
        except sqlite3.OperationalError:
            pass

        blocked_ancestors = blocked_roots | trashed_folder_ids

        def _is_blocked_folder(folder_id: Optional[int]) -> bool:
            return bool(folder_id is not None and _has_ancestor_in(folder_id, blocked_ancestors, parent_map, include_self=True))

        for item_id in list(selected_folder_ids):
            if _is_blocked_folder(item_id):
                selected_folder_ids.discard(item_id)

        for item_type, item_id in normalized_items:
            if item_type == "folder":
                if item_id not in selected_folder_ids or _has_ancestor_in(item_id, selected_folder_ids, parent_map, include_self=False):
                    continue
                cursor.execute(
                    "SELECT id, name, COALESCE(folder_type, 'normal') as folder_type FROM folders WHERE id = ?",
                    (item_id,),
                )
                frow = cursor.fetchone()
                if not frow or _is_blocked_folder(frow["id"]):
                    continue
                counters["folder_count"] += 1
                children = _collect_folder_children(cursor, frow["id"], visited_folders, unique_files, counters)
                root_items.append({
                    "type": "folder",
                    "name": frow["name"],
                    "children": children,
                })
            else:
                if item_id in trashed_file_ids:
                    continue
                cursor.execute(
                    """
                    SELECT m.id as map_id, m.folder_id, m.name, m.modif_date,
                           f.id as file_id, f.hash, f.size, f.map_msg_id,
                           f.preview_msg_id, f.preview_hash, f.has_thumb, f.thumb_src_folder_id,
                           f.forward_key
                    FROM file_folder_map m
                    JOIN files f ON m.file_id = f.id
                    WHERE m.id = ?
                    """,
                    (item_id,),
                )
                row = cursor.fetchone()
                if (
                    row
                    and not _is_blocked_folder(row["folder_id"])
                    and not _has_ancestor_in(row["folder_id"], selected_folder_ids, parent_map, include_self=True)
                ):
                    node = _register_file_row(row, unique_files, counters)
                    if node is not None:
                        root_items.append(node)

    counters["item_count"] = len(root_items)
    return root_items, unique_files, counters


def build_structure_preview(root_items: List[Dict[str, Any]], max_nodes: int = 200) -> List[Dict[str, Any]]:
    """Build a bounded structural preview list suitable for storing in share_db."""
    budget = [max_nodes]

    def _walk(nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for node in nodes:
            if budget[0] <= 0:
                break
            budget[0] -= 1
            if node.get("type") == "folder":
                out.append({
                    "type": "folder",
                    "name": node.get("name", ""),
                    "children": _walk(node.get("children") or []),
                })
            else:
                out.append({
                    "type": "file",
                    "name": node.get("name", ""),
                    "size": node.get("size", 0),
                })
        return out

    return _walk(root_items)


def summarize_package_tree(root_items: List[Dict[str, Any]], max_nodes: int = 500) -> Dict[str, Any]:
    """Compute aggregate counts, total size, and a bounded preview tree from decrypted package items."""
    counts = {"folder_count": 0, "file_count": 0, "total_size": 0.0, "total_nodes": 0}
    budget = [max_nodes]

    def _walk(nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            counts["total_nodes"] += 1
            ntype = node.get("type")
            if ntype == "folder":
                counts["folder_count"] += 1
                sub_children = node.get("children") or []
                if budget[0] > 0:
                    budget[0] -= 1
                    built_children = _walk(sub_children)
                    out.append({
                        "type": "folder",
                        "name": str(node.get("name") or ""),
                        "children": built_children,
                    })
                else:
                    _count_only(sub_children)
            elif ntype == "file":
                fsize = float(node.get("size") or 0)
                counts["file_count"] += 1
                counts["total_size"] += fsize
                if budget[0] > 0:
                    budget[0] -= 1
                    out.append({
                        "type": "file",
                        "name": str(node.get("name") or ""),
                        "size": fsize,
                    })
        return out

    def _count_only(nodes: List[Dict[str, Any]]) -> None:
        for node in nodes or []:
            if not isinstance(node, dict):
                continue
            counts["total_nodes"] += 1
            if node.get("type") == "folder":
                counts["folder_count"] += 1
                _count_only(node.get("children") or [])
            elif node.get("type") == "file":
                counts["file_count"] += 1
                counts["total_size"] += float(node.get("size") or 0)

    preview = _walk(root_items)
    return {
        "folder_count": counts["folder_count"],
        "file_count": counts["file_count"],
        "total_size": counts["total_size"],
        "structure_preview": preview,
        "truncated": counts["total_nodes"] > max_nodes,
    }
