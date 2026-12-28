"""Independent modal TDrive cloud folder tree picker dialog."""

from typing import Any, Dict, List, Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.workspace.icons import get_svg_icon
from core_app.presentation.native_ui.workspace.styled_tooltip import set_styled_tooltip


def build_folder_path_str(folders: List[Dict[str, Any]], folder_id: Optional[int]) -> str:
    """Resolve full breadcrumb path (e.g. 'TDrive / Videos / YouTube') with cycle protection."""
    by_id: Dict[int, Dict[str, Any]] = {}
    root_name = "TDrive"
    for f in folders or []:
        if not isinstance(f, dict) or f.get("id") is None:
            continue
        fid = int(f["id"])
        by_id[fid] = f
        if f.get("parent_id") is None:
            root_name = str(f.get("name") or "TDrive")

    if folder_id is None or int(folder_id) not in by_id:
        return root_name

    parts: List[str] = []
    seen = set()
    cur_id: Optional[int] = int(folder_id)
    while cur_id is not None and cur_id in by_id and cur_id not in seen:
        seen.add(cur_id)
        node = by_id[cur_id]
        parts.append(str(node.get("name") or cur_id))
        parent_val = node.get("parent_id")
        cur_id = int(parent_val) if parent_val is not None else None
    parts.reverse()
    return " / ".join(parts) if parts else root_name


class CloudFolderPickerDialog(QDialog):
    """Standalone recursive tree-view folder picker matching TDrive Light/Dark design tokens."""

    folder_create_requested = Signal(str, int)

    def __init__(
        self,
        folders: Optional[List[Dict[str, Any]]] = None,
        selected_folder_id: Optional[int] = None,
        theme: str = "light",
        parent=None,
    ):
        super().__init__(parent)
        self.setObjectName("cloudFolderPickerDialog")
        self.setModal(True)
        self.resize(460, 520)
        self.setMinimumSize(380, 420)

        self._theme = "dark" if str(theme or "light").lower() == "dark" else "light"
        self._folders: List[Dict[str, Any]] = []
        self._selected_id: Optional[int] = int(selected_folder_id) if selected_folder_id is not None else None
        self._pending_new_under_parent: Optional[int] = None
        self._known_ids: set[int] = set()
        self._items_by_id: Dict[int, QTreeWidgetItem] = {}

        self._build_ui()
        self.retranslate_ui()
        self.apply_theme(self._theme)
        self.set_folders(folders or [], selected_folder_id=self._selected_id)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        self._search_input = QLineEdit(self)
        self._search_input.setObjectName("fpSearchInput")
        self._search_input.setFixedHeight(34)
        self._search_input.setClearButtonEnabled(True)
        self._search_input.textChanged.connect(self._apply_search_filter)
        root.addWidget(self._search_input)

        self._tree = QTreeWidget(self)
        self._tree.setObjectName("fpTree")
        self._tree.setHeaderHidden(True)
        self._tree.setIconSize(QSize(15, 15))
        self._tree.setIndentation(18)
        self._tree.setAnimated(False)
        self._tree.currentItemChanged.connect(self._on_current_item_changed)
        self._tree.itemDoubleClicked.connect(lambda _item, _col: self.accept())
        root.addWidget(self._tree, 1)

        self._preview_lbl = QLabel("", self)
        self._preview_lbl.setObjectName("fpPreviewLabel")
        self._preview_lbl.setMinimumWidth(0)
        self._preview_lbl.setWordWrap(True)
        root.addWidget(self._preview_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self._new_sub_btn = QPushButton("", self)
        self._new_sub_btn.setObjectName("fpSecBtn")
        self._new_sub_btn.setFixedHeight(34)
        self._new_sub_btn.setIconSize(QSize(14, 14))
        self._new_sub_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._new_sub_btn.clicked.connect(self._on_new_subfolder_clicked)

        self._cancel_btn = QPushButton("", self)
        self._cancel_btn.setObjectName("fpSecBtn")
        self._cancel_btn.setFixedHeight(34)
        self._cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_btn.clicked.connect(self.reject)

        self._confirm_btn = QPushButton("", self)
        self._confirm_btn.setObjectName("fpPrimaryBtn")
        self._confirm_btn.setFixedHeight(34)
        self._confirm_btn.setDefault(True)
        self._confirm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._confirm_btn.clicked.connect(self.accept)

        btn_row.addWidget(self._new_sub_btn, 0)
        btn_row.addStretch(1)
        btn_row.addWidget(self._cancel_btn, 0)
        btn_row.addWidget(self._confirm_btn, 0)
        root.addLayout(btn_row)

    def retranslate_ui(self) -> None:
        self.setWindowTitle(get_localized_text("browser.folder_picker_title", "Select TDrive Cloud Folder"))
        self._search_input.setPlaceholderText(get_localized_text("browser.folder_picker_search", "Search folders..."))
        self._new_sub_btn.setText(get_localized_text("browser.folder_picker_new_sub", "New Subfolder"))
        self._cancel_btn.setText(get_localized_text("browser.folder_picker_cancel", "Cancel"))
        self._confirm_btn.setText(get_localized_text("browser.folder_picker_confirm", "Confirm"))
        self._update_preview_label()

    def set_folders(
        self,
        folders: List[Dict[str, Any]],
        selected_folder_id: Optional[int] = None,
        select_new_under_parent: Optional[int] = None,
    ) -> None:
        prev_known = set(self._known_ids)
        self._folders = [dict(f) for f in (folders or []) if isinstance(f, dict) and f.get("id") is not None]
        self._known_ids = {int(f["id"]) for f in self._folders}

        target_parent = select_new_under_parent if select_new_under_parent is not None else self._pending_new_under_parent
        self._pending_new_under_parent = None

        chosen_id = int(selected_folder_id) if selected_folder_id is not None else self._selected_id
        if target_parent is not None:
            new_children = [
                int(f["id"])
                for f in self._folders
                if int(f["id"]) not in prev_known and f.get("parent_id") is not None and int(f["parent_id"]) == int(target_parent)
            ]
            if new_children:
                chosen_id = max(new_children)

        if chosen_id is None or chosen_id not in self._known_ids:
            root_rows = [f for f in self._folders if f.get("parent_id") is None]
            chosen_id = int(root_rows[0]["id"]) if root_rows else (int(self._folders[0]["id"]) if self._folders else None)
        self._selected_id = chosen_id

        self._rebuild_tree()
        self._apply_search_filter(self._search_input.text())

    def _rebuild_tree(self) -> None:
        self._tree.blockSignals(True)
        try:
            self._tree.clear()
            self._items_by_id.clear()
            is_dark = self._theme == "dark"
            folder_icon = get_svg_icon("folder", "#4F86E8" if is_dark else "#2563EB", 15)

            children_map: Dict[Optional[int], List[Dict[str, Any]]] = {}
            all_ids = {int(f["id"]) for f in self._folders}
            for row in self._folders:
                pid_raw = row.get("parent_id")
                pid = int(pid_raw) if (pid_raw is not None and int(pid_raw) in all_ids and int(pid_raw) != int(row["id"])) else None
                children_map.setdefault(pid, []).append(row)

            visited: set[int] = set()

            def _populate(parent_id: Optional[int], parent_item: Optional[QTreeWidgetItem]) -> None:
                rows = sorted(
                    children_map.get(parent_id, []),
                    key=lambda r: (str(r.get("name") or "").lower(), int(r["id"])),
                )
                for row in rows:
                    fid = int(row["id"])
                    if fid in visited:
                        continue
                    visited.add(fid)
                    name = str(row.get("name") or fid)
                    item = QTreeWidgetItem([name])
                    item.setIcon(0, folder_icon)
                    item.setData(0, Qt.ItemDataRole.UserRole, fid)
                    if parent_item is None:
                        self._tree.addTopLevelItem(item)
                    else:
                        parent_item.addChild(item)
                    self._items_by_id[fid] = item
                    _populate(fid, item)

            _populate(None, None)

            for i in range(self._tree.topLevelItemCount()):
                top_item = self._tree.topLevelItem(i)
                if top_item is not None:
                    top_item.setExpanded(True)

            if self._selected_id is not None and self._selected_id in self._items_by_id:
                target_item = self._items_by_id[self._selected_id]
                anc = target_item.parent()
                while anc is not None:
                    anc.setExpanded(True)
                    anc = anc.parent()
                self._tree.setCurrentItem(target_item)
                self._tree.scrollToItem(target_item)
        finally:
            self._tree.blockSignals(False)
        self._update_preview_label()

    def _apply_search_filter(self, query: str) -> None:
        needle = str(query or "").strip().lower()

        def _visit(item: QTreeWidgetItem) -> bool:
            matched_self = not needle or needle in item.text(0).lower()
            any_child_visible = False
            for idx in range(item.childCount()):
                if _visit(item.child(idx)):
                    any_child_visible = True
            visible = matched_self or any_child_visible
            item.setHidden(not visible)
            if needle and any_child_visible:
                item.setExpanded(True)
            return visible

        for i in range(self._tree.topLevelItemCount()):
            top_item = self._tree.topLevelItem(i)
            if top_item is not None:
                _visit(top_item)

    def _on_current_item_changed(self, current: Optional[QTreeWidgetItem], _prev: Optional[QTreeWidgetItem]) -> None:
        if current is not None:
            fid = current.data(0, Qt.ItemDataRole.UserRole)
            self._selected_id = int(fid) if fid is not None else self._selected_id
        self._update_preview_label()

    def _update_preview_label(self) -> None:
        path_str = self.selected_folder_path()
        text = get_localized_text("browser.folder_picker_selected", "Selected: {path}").replace("{path}", path_str)
        self._preview_lbl.setText(text)
        set_styled_tooltip(self._preview_lbl, path_str, placement="top")

    def _on_new_subfolder_clicked(self) -> None:
        parent_id = self._selected_id
        if parent_id is None:
            root_rows = [f for f in self._folders if f.get("parent_id") is None]
            parent_id = int(root_rows[0]["id"]) if root_rows else 1
        title = get_localized_text("browser.dialog_new_folder_title", "New Folder")
        prompt = get_localized_text("browser.dialog_new_folder_label", "Folder name:")
        name, ok = QInputDialog.getText(self, title, prompt)
        if ok and name.strip():
            self._pending_new_under_parent = int(parent_id)
            self.folder_create_requested.emit(name.strip(), int(parent_id))

    def selected_folder_id(self) -> Optional[int]:
        return self._selected_id

    def selected_folder_path(self) -> str:
        return build_folder_path_str(self._folders, self._selected_id)

    def apply_theme(self, theme: str) -> None:
        is_dark = str(theme or "light").lower() == "dark"
        self._theme = "dark" if is_dark else "light"
        if is_dark:
            bg, card_bg, subtle_bg = "#1C2029", "#232834", "#171B23"
            border, border_strong = "rgba(210, 220, 238, 0.08)", "rgba(210, 220, 238, 0.14)"
            fg, sec_fg, hover_bg = "#C6CDD8", "#909AA8", "#2B3140"
            accent, accent_hover = "#4F86E8", "#6496EE"
            sel_bg = "rgba(79, 134, 232, 0.18)"
        else:
            bg, card_bg, subtle_bg = "#FFFFFF", "#F7F9FC", "#F8FAFC"
            border, border_strong = "rgba(15, 23, 42, 0.08)", "rgba(15, 23, 42, 0.14)"
            fg, sec_fg, hover_bg = "#0F172A", "#475569", "#EEF2F7"
            accent, accent_hover = "#2563EB", "#1D4ED8"
            sel_bg = "rgba(37, 99, 235, 0.10)"

        self._new_sub_btn.setIcon(get_svg_icon("folder_plus", sec_fg, 14))
        self.setStyleSheet(
            f"""
            QDialog#cloudFolderPickerDialog {{
                background-color: {bg};
                color: {fg};
                font-family: 'Segoe UI Variable', 'Inter', 'Noto Sans TC', 'Microsoft JhengHei UI', sans-serif;
            }}
            QLineEdit#fpSearchInput {{
                background-color: {subtle_bg};
                color: {fg};
                border: 1px solid {border_strong};
                border-radius: 8px;
                padding: 0 10px;
                font-size: 12px;
            }}
            QLineEdit#fpSearchInput:focus {{
                border-color: {accent};
                background-color: {bg};
            }}
            QTreeWidget#fpTree {{
                background-color: {card_bg};
                color: {fg};
                border: 1px solid {border};
                border-radius: 10px;
                padding: 6px;
                font-size: 13px;
                outline: none;
            }}
            QTreeWidget#fpTree::item {{
                height: 30px;
                padding: 2px 6px;
            }}
            QTreeWidget#fpTree::item:hover {{
                background-color: {hover_bg};
            }}
            QTreeWidget#fpTree::item:selected {{
                background-color: {sel_bg};
                color: {accent};
                font-weight: 600;
            }}
            QLabel#fpPreviewLabel {{
                background-color: {card_bg};
                color: {sec_fg};
                border: 1px solid {border};
                border-radius: 8px;
                padding: 7px 10px;
                font-size: 12px;
            }}
            QPushButton#fpPrimaryBtn {{
                background: {accent};
                color: #FFFFFF;
                border: none;
                border-radius: 8px;
                padding: 0 16px;
                font-weight: 600;
                font-size: 12px;
            }}
            QPushButton#fpPrimaryBtn:hover {{ background: {accent_hover}; }}
            QPushButton#fpSecBtn {{
                background: transparent;
                color: {sec_fg};
                border: 1px solid {border_strong};
                border-radius: 8px;
                padding: 0 12px;
                font-size: 12px;
            }}
            QPushButton#fpSecBtn:hover {{
                background: {hover_bg};
                color: {fg};
            }}
            """
        )
        if self._folders:
            self._rebuild_tree()
