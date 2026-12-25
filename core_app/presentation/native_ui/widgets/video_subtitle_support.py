"""Subtitle normalization, same-folder matching, and cloud picker dialog for VideoPlayerWidget."""

import os
import re
import uuid

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.widgets.video_player_theme import get_video_player_palette

SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt", ".sub", ".smi")
SUBTITLE_FILE_DIALOG_FILTER = (
    "Subtitle Files (*.srt *.ass *.ssa *.vtt *.sub *.smi);;All Files (*.*)"
)
_TEXT_ENCODINGS = ("utf-8-sig", "utf-16", "cp950", "gb18030", "shift_jis", "cp1252", "latin-1")
_LANG_PRIORITY_TOKENS = (
    ("zh-tw", 1),
    ("zh_tw", 1),
    ("cht", 1),
    ("tc", 1),
    ("hant", 1),
    ("zh-cn", 2),
    ("zh_cn", 2),
    ("chs", 2),
    ("sc", 2),
    ("hans", 2),
    ("zh", 2),
    ("en", 3),
    ("eng", 3),
)


def is_subtitle_file(path_or_name: str) -> bool:
    """Return True when the given path or filename has a supported subtitle extension."""
    ext = os.path.splitext(str(path_or_name or "").strip())[1].lower()
    return ext in SUBTITLE_EXTENSIONS


def decode_subtitle_bytes(raw_bytes: bytes) -> str | None:
    """Decode subtitle bytes into text, returning None for binary payloads."""
    if not raw_bytes:
        return ""
    has_utf16_bom = raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff"))
    if b"\x00" in raw_bytes and not has_utf16_bom:
        # Guard against binary subtitle formats (e.g. VobSub) while still checking UTF-16LE/BE without BOM.
        if len(raw_bytes) % 2 == 0:
            try:
                decoded_utf16 = raw_bytes.decode("utf-16-le")
                sample = decoded_utf16[:256]
                if decoded_utf16.count("\x00") == 0 and any(marker in sample for marker in ("-->", "\n", "WEBVTT", "[Script Info]")):
                    return decoded_utf16
            except UnicodeDecodeError:
                pass
        return None
    for encoding in _TEXT_ENCODINGS:
        if encoding == "utf-16" and not has_utf16_bom:
            continue
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def _sanitize_temp_filename(file_name: str, default_ext: str = ".srt") -> str:
    """Build a safe single-segment filename preserving a valid subtitle extension."""
    base = os.path.basename(str(file_name or "subtitle"))
    stem, ext = os.path.splitext(base)
    ext = ext.lower() if ext.lower() in SUBTITLE_EXTENSIONS else default_ext
    safe_stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", stem).strip(" .") or "subtitle"
    return f"{uuid.uuid4().hex[:8]}_{safe_stem[:80]}{ext}"


def prepare_utf8_subtitle_bytes(raw_bytes: bytes, file_name: str, temp_dir: str) -> str:
    """Write normalized UTF-8 subtitle bytes (or raw bytes if binary) into temp_dir."""
    os.makedirs(temp_dir, exist_ok=True)
    target_path = os.path.join(temp_dir, _sanitize_temp_filename(file_name))
    decoded = decode_subtitle_bytes(raw_bytes)
    payload = decoded.encode("utf-8") if decoded is not None else raw_bytes
    with open(target_path, "wb") as fh:
        fh.write(payload)
    return target_path


def prepare_utf8_subtitle_file(source_path: str, temp_dir: str) -> str:
    """Normalize a local subtitle file into a UTF-8 copy inside temp_dir."""
    with open(source_path, "rb") as fh:
        raw_bytes = fh.read()
    return prepare_utf8_subtitle_bytes(raw_bytes, os.path.basename(source_path), temp_dir)


def _match_rank(video_stem: str, sub_name: str) -> int | None:
    """Return sort priority for a matching subtitle name, or None when it does not match."""
    sub_stem = os.path.splitext(str(sub_name or "").strip())[0].lower()
    if not video_stem or not sub_stem:
        return None
    if sub_stem == video_stem:
        return 0
    for sep in (".", "_", "-"):
        prefix = video_stem + sep
        if sub_stem.startswith(prefix):
            suffix = sub_stem[len(prefix):]
            tokens = [tok for tok in re.split(r"[._\-\s]+", suffix) if tok]
            for key, rank in _LANG_PRIORITY_TOKENS:
                if suffix == key or suffix.startswith(key + ".") or suffix.startswith(key + "_") or suffix.startswith(key + "-") or key in tokens:
                    return rank
            return 10
    return None


def find_matching_cloud_subtitles(
    video_name: str,
    folder_id: int | None,
    subtitle_rows: list[dict],
) -> list[dict]:
    """Return same-folder subtitle rows matching video_name, ordered by best language priority."""
    if folder_id is None or not video_name or not subtitle_rows:
        return []
    video_stem = os.path.splitext(str(video_name).strip())[0].lower()
    if not video_stem:
        return []
    matches: list[tuple[int, str, dict]] = []
    target_folder = int(folder_id)
    for row in subtitle_rows:
        row_folder = row.get("folder_id")
        if row_folder is None or int(row_folder) != target_folder:
            continue
        rank = _match_rank(video_stem, str(row.get("name") or ""))
        if rank is not None:
            matches.append((rank, str(row.get("name") or "").lower(), row))
    matches.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in matches]


class CloudSubtitlePickerDialog(QDialog):
    """Native themed dialog for searching and picking a subtitle file stored in TDrive."""

    def __init__(
        self,
        subtitle_rows: list[dict],
        *,
        current_folder_id: int | None = None,
        theme: str = "dark",
        parent=None,
    ):
        super().__init__(parent)
        self._all_rows = list(subtitle_rows or [])
        self._current_folder_id = int(current_folder_id) if current_folder_id is not None else None
        self._selected: dict | None = None
        self._theme = str(theme or "dark")

        self.setWindowTitle(
            get_localized_text("native.video_cloud_sub_title", "Select Cloud Subtitle")
        )
        self.setMinimumSize(460, 400)
        self.resize(520, 440)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        self.header_label = QLabel(
            get_localized_text("native.video_cloud_sub_title", "Select Cloud Subtitle")
        )
        layout.addWidget(self.header_label)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(
            get_localized_text("native.video_cloud_sub_search", "Search subtitle filename or folder...")
        )
        self.search_input.textChanged.connect(self._populate_list)
        layout.addWidget(self.search_input)

        self.list_widget = QListWidget()
        self.list_widget.itemDoubleClicked.connect(lambda _item: self._accept_selected())
        self.list_widget.currentItemChanged.connect(lambda _curr, _prev: self._sync_ok_button())
        layout.addWidget(self.list_widget, 1)

        self.empty_label = QLabel(
            get_localized_text("native.video_cloud_sub_empty", "No subtitle files found in TDrive.")
        )
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.hide()
        layout.addWidget(self.empty_label)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        self.cancel_btn = QPushButton(get_localized_text("common.cancel", "Cancel"))
        self.cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.cancel_btn)

        self.import_btn = QPushButton(
            get_localized_text("native.video_cloud_sub_import", "Import")
        )
        self.import_btn.setDefault(True)
        self.import_btn.clicked.connect(self._accept_selected)
        btn_row.addWidget(self.import_btn)
        layout.addLayout(btn_row)

        self.apply_theme(self._theme)
        self._populate_list("")

    def apply_theme(self, theme: str) -> None:
        """Apply Cool Porcelain or Matte Charcoal styling to the dialog."""
        pal = get_video_player_palette(theme)
        self._theme = pal["name"]
        self.setStyleSheet(
            f"""
            QDialog {{
                background-color: {pal['canvas_bg']};
                color: {pal['text_primary']};
                font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif;
            }}
            QLabel {{
                color: {pal['text_primary']};
                background: transparent;
            }}
            QLineEdit {{
                background-color: {pal['subtle_bg']};
                color: {pal['text_primary']};
                border: 1px solid {pal['surface_border']};
                border-radius: 8px;
                padding: 7px 10px;
                font-size: 12.5px;
            }}
            QLineEdit:focus {{
                border: 1px solid {pal['accent']};
            }}
            QListWidget {{
                background-color: {pal['subtle_bg']};
                color: {pal['text_primary']};
                border: 1px solid {pal['surface_border']};
                border-radius: 10px;
                padding: 4px;
                outline: none;
            }}
            QListWidget::item {{
                padding: 8px 10px;
                border-radius: 6px;
            }}
            QListWidget::item:hover {{
                background-color: {pal['hover_bg']};
            }}
            QListWidget::item:selected {{
                background-color: {pal['menu_selected_bg']};
                color: {pal['menu_selected_fg']};
            }}
            QPushButton {{
                background-color: {pal['subtle_bg']};
                color: {pal['text_primary']};
                border: 1px solid {pal['surface_border']};
                border-radius: 8px;
                padding: 6px 16px;
                font-size: 12.5px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background-color: {pal['hover_bg']};
            }}
            QPushButton:default {{
                background-color: {pal['accent']};
                color: #FFFFFF;
                border-color: {pal['accent']};
            }}
            QPushButton:default:disabled {{
                opacity: 0.5;
            }}
            """
        )
        self.header_label.setStyleSheet(
            f"color: {pal['text_primary']}; font-size: 15px; font-weight: 700; background: transparent;"
        )
        self.empty_label.setStyleSheet(
            f"color: {pal['text_muted']}; font-size: 12.5px; padding: 12px; background: transparent;"
        )

    def _populate_list(self, query: str) -> None:
        """Filter and render subtitle rows with same-folder entries pinned at the top."""
        needle = str(query or "").strip().lower()
        same_folder_tag = get_localized_text("native.video_cloud_sub_same_folder", "Same Folder")

        def _is_same_folder(row: dict) -> bool:
            fid = row.get("folder_id")
            return self._current_folder_id is not None and fid is not None and int(fid) == self._current_folder_id

        filtered = []
        for row in self._all_rows:
            name = str(row.get("name") or "")
            folder_path = str(row.get("folder_path") or "")
            if needle and needle not in name.lower() and needle not in folder_path.lower():
                continue
            filtered.append(row)

        filtered.sort(key=lambda r: (0 if _is_same_folder(r) else 1, str(r.get("name") or "").lower()))

        self.list_widget.clear()
        for row in filtered:
            name = str(row.get("name") or "")
            folder_path = str(row.get("folder_path") or "")
            size_str = str(row.get("size") or "")
            prefix = f"[{same_folder_tag}] " if _is_same_folder(row) else ""
            meta = " • ".join(part for part in (folder_path, size_str) if part)
            text = f"{prefix}{name}\n{meta}" if meta else f"{prefix}{name}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, row)
            self.list_widget.addItem(item)

        has_items = self.list_widget.count() > 0
        self.list_widget.setVisible(has_items)
        self.empty_label.setVisible(not has_items)
        if has_items:
            self.list_widget.setCurrentRow(0)
        self._sync_ok_button()

    def _sync_ok_button(self) -> None:
        self.import_btn.setEnabled(self.list_widget.currentItem() is not None)

    def _accept_selected(self) -> None:
        item = self.list_widget.currentItem()
        if item is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(data, dict):
            self._selected = data
            self.accept()

    def selected_subtitle(self) -> dict | None:
        """Return the accepted subtitle row dictionary, or None if cancelled."""
        return self._selected
