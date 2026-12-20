"""Collapsible 340-440px right QSplitter ingest configuration panel for WebBrowserWorkspace."""

from pathlib import Path
import re
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from core_app.application.ingest.process_utils import parse_time_frame
from core_app.application.ingest.url_router import IngestUrlRouter
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager, get_localized_text
from core_app.presentation.native_ui.workspace.cloud_folder_picker_dialog import (
    CloudFolderPickerDialog,
    build_folder_path_str,
)
from core_app.presentation.native_ui.workspace.format_catalog import (
    _PanelComboBox,
    build_format_options,
)
from core_app.presentation.native_ui.workspace.icons import get_svg_icon
from core_app.presentation.native_ui.workspace.styled_tooltip import set_styled_tooltip

_HLS_OR_DASH_HINTS = (".m3u8", ".mpd")
_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _sanitize_filename_input(raw: str) -> str:
    cleaned = _INVALID_FILENAME_RE.sub("_", str(raw or "")).strip().strip(".")
    return cleaned[:120]


class _ClickablePathCard(QFrame):
    """Compact path display frame acting as a clickable trigger for CloudFolderPickerDialog."""

    clicked = Signal()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class DownloadPanelWidget(QFrame):
    """Right-side QSplitter panel supporting custom filenames, Cloud tree picker, and Local disk save."""

    ingest_submitted = Signal(dict)
    collapse_requested = Signal()
    folder_create_requested = Signal(str, int)
    tools_retry_requested = Signal()
    parse_page_requested = Signal()
    parse_url_requested = Signal(str, str)
    mse_capture_start_requested = Signal()
    mse_capture_save_requested = Signal(dict)
    mse_capture_cancel_requested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("downloadPanelWidget")
        self.setMinimumWidth(340)
        self.setMaximumWidth(440)
        self._theme = "light"
        self._current_url = ""
        self._current_strategy = ""
        sm = SettingsManager()
        saved_track = str(sm.get("lastIngestTrackMode", "av") or "av").strip().lower()
        self._track_mode = saved_track if saved_track in ("av", "audio", "video") else "av"
        saved_save = str(sm.get("lastIngestSaveMode", "cloud") or "cloud").strip().lower()
        self._save_mode = "local" if saved_save == "local" else "cloud"
        self._parsed_meta: Dict[str, Any] = {}
        self._candidates: List[Dict[str, Any]] = []
        self._batch_urls: List[str] = []
        self._batch_entries: List[Dict[str, str]] = []
        self._folders: List[Dict[str, Any]] = []
        self._selected_folder_id: Optional[int] = None
        self._active_folder_dialog: Optional[CloudFolderPickerDialog] = None
        self._allow_duplicate = False
        self._dup_file_name = ""
        self._filename_user_edited = False
        self._is_parsing = False
        self._mse_active = False
        self._mse_video_bytes = 0
        self._mse_audio_bytes = 0
        self._mse_total_bytes = 0
        self._mse_note = ""
        self._build_ui()
        self._init_default_local_dir()
        self.retranslate_ui()
        self._restore_saved_ingest_prefs(sm)
        self.apply_theme(self._theme)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QFrame(self)
        header.setObjectName("dpHeader")
        h_layout = QHBoxLayout(header)
        h_layout.setContentsMargins(16, 12, 12, 12)
        self._header_title = QLabel("", header)
        self._header_title.setObjectName("dpTitle")
        self._parse_page_btn = QPushButton("", header)
        self._parse_page_btn.setObjectName("dpCloseBtn")
        self._parse_page_btn.setFixedSize(26, 26)
        self._parse_page_btn.setIconSize(QSize(13, 13))
        self._parse_page_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._parse_page_btn.clicked.connect(self.parse_page_requested.emit)
        self._close_btn = QPushButton("", header)
        self._close_btn.setObjectName("dpCloseBtn")
        self._close_btn.setFixedSize(26, 26)
        self._close_btn.setIconSize(QSize(13, 13))
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.clicked.connect(self.collapse_requested.emit)
        h_layout.addWidget(self._header_title, 1)
        h_layout.addWidget(self._parse_page_btn, 0)
        h_layout.addWidget(self._close_btn, 0)
        root.addWidget(header)

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.viewport().installEventFilter(self)

        self._body = QWidget()
        self._body.setObjectName("dpBody")
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(16, 14, 16, 14)
        self._body_layout.setSpacing(10)

        self._drm_banner = QLabel("", self._body)
        self._drm_banner.setObjectName("dpWarnBanner")
        self._drm_banner.setWordWrap(True)
        self._drm_banner.setMinimumWidth(0)
        self._drm_banner.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._drm_banner.hide()
        self._body_layout.addWidget(self._drm_banner)

        self._tool_banner = QFrame(self._body)
        self._tool_banner.setObjectName("dpToolBanner")
        self._tool_banner.setProperty("state", "info")
        tb_layout = QHBoxLayout(self._tool_banner)
        tb_layout.setContentsMargins(10, 8, 10, 8)
        tb_layout.setSpacing(8)
        self._tool_banner_lbl = QLabel("", self._tool_banner)
        self._tool_banner_lbl.setWordWrap(True)
        self._tool_banner_lbl.setMinimumWidth(0)
        self._tool_banner_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._tool_retry_btn = QPushButton("", self._tool_banner)
        self._tool_retry_btn.setObjectName("dpToolRetryBtn")
        self._tool_retry_btn.setFixedHeight(26)
        self._tool_retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._tool_retry_btn.clicked.connect(self.tools_retry_requested.emit)
        self._tool_retry_btn.hide()
        tb_layout.addWidget(self._tool_banner_lbl, 1)
        tb_layout.addWidget(self._tool_retry_btn, 0)
        self._tool_banner.hide()
        self._body_layout.addWidget(self._tool_banner)

        self._dup_banner = QFrame(self._body)
        self._dup_banner.setObjectName("dpWarnFrame")
        dup_layout = QVBoxLayout(self._dup_banner)
        dup_layout.setContentsMargins(10, 8, 10, 8)
        self._dup_label = QLabel("", self._dup_banner)
        self._dup_label.setWordWrap(True)
        self._dup_label.setMinimumWidth(0)
        self._dup_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._dup_check = QCheckBox("", self._dup_banner)
        self._dup_check.toggled.connect(lambda chk: setattr(self, "_allow_duplicate", bool(chk)))
        dup_layout.addWidget(self._dup_label)
        dup_layout.addWidget(self._dup_check)
        self._dup_banner.hide()
        self._body_layout.addWidget(self._dup_banner)

        summary_card = QFrame(self._body)
        summary_card.setObjectName("dpCard")
        sc_layout = QVBoxLayout(summary_card)
        sc_layout.setContentsMargins(12, 10, 12, 10)
        sc_layout.setSpacing(6)
        self._media_title_lbl = QLabel("", summary_card)
        self._media_title_lbl.setObjectName("dpCardTitle")
        self._media_title_lbl.setWordWrap(True)
        self._media_title_lbl.setMinimumWidth(0)
        self._media_title_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._strategy_badge = QLabel("", summary_card)
        self._strategy_badge.setObjectName("dpStrategyBadge")
        self._strategy_badge.hide()
        self._media_url_lbl = QLabel("", summary_card)
        self._media_url_lbl.setObjectName("dpCardSub")
        self._media_url_lbl.setWordWrap(True)
        self._media_url_lbl.setMinimumWidth(0)
        self._media_url_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        sc_layout.addWidget(self._media_title_lbl)
        sc_layout.addWidget(self._strategy_badge, 0, Qt.AlignmentFlag.AlignLeft)
        sc_layout.addWidget(self._media_url_lbl)
        self._body_layout.addWidget(summary_card)

        self._filename_label = QLabel("", self._body)
        self._filename_label.setObjectName("dpFieldLabel")
        self._filename_input = QLineEdit(self._body)
        self._filename_input.setObjectName("dpInput")
        self._filename_input.setFixedHeight(34)
        self._filename_input.setClearButtonEnabled(True)
        self._filename_input.textEdited.connect(lambda _t: setattr(self, "_filename_user_edited", True))
        self._body_layout.addWidget(self._filename_label)
        self._body_layout.addWidget(self._filename_input)

        self._track_mode_label = QLabel("", self._body)
        self._track_mode_label.setObjectName("dpFieldLabel")
        self._body_layout.addWidget(self._track_mode_label)

        track_bar = QFrame(self._body)
        track_bar.setObjectName("dpSegBar")
        self._track_mode_bar = track_bar
        track_layout = QHBoxLayout(track_bar)
        track_layout.setContentsMargins(3, 3, 3, 3)
        track_layout.setSpacing(4)
        self._track_av_btn = QPushButton("", track_bar)
        self._track_av_btn.setObjectName("dpSegBtn")
        self._track_av_btn.setFixedHeight(30)
        self._track_av_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._track_av_btn.clicked.connect(lambda: self._set_track_mode("av"))

        self._track_audio_btn = QPushButton("", track_bar)
        self._track_audio_btn.setObjectName("dpSegBtn")
        self._track_audio_btn.setFixedHeight(30)
        self._track_audio_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._track_audio_btn.clicked.connect(lambda: self._set_track_mode("audio"))

        self._track_video_btn = QPushButton("", track_bar)
        self._track_video_btn.setObjectName("dpSegBtn")
        self._track_video_btn.setFixedHeight(30)
        self._track_video_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._track_video_btn.clicked.connect(lambda: self._set_track_mode("video"))
        track_layout.addWidget(self._track_av_btn, 1)
        track_layout.addWidget(self._track_audio_btn, 1)
        track_layout.addWidget(self._track_video_btn, 1)
        self._body_layout.addWidget(track_bar)

        self._format_label = QLabel("", self._body)
        self._format_label.setObjectName("dpFieldLabel")
        self._format_combo = _PanelComboBox(self._body)
        self._sub_label = QLabel("", self._body)
        self._sub_label.setObjectName("dpFieldLabel")
        self._sub_combo = _PanelComboBox(self._body)
        self._sub_combo.currentIndexChanged.connect(lambda _idx: self._update_track_mode_ui())

        self._sub_lang_label = QLabel("", self._body)
        self._sub_lang_label.setObjectName("dpFieldLabel")
        self._sub_lang_combo = _PanelComboBox(self._body)

        self._time_label = QLabel("", self._body)
        self._time_label.setObjectName("dpFieldLabel")
        self._time_row_widget = QWidget(self._body)
        time_row = QHBoxLayout(self._time_row_widget)
        time_row.setContentsMargins(0, 0, 0, 0)
        time_row.setSpacing(6)
        self._time_start_input = QLineEdit(self._time_row_widget)
        self._time_start_input.setObjectName("dpInput")
        self._time_start_input.setFixedHeight(32)
        self._time_sep_lbl = QLabel("-", self._time_row_widget)
        self._time_sep_lbl.setObjectName("dpFieldLabel")
        self._time_end_input = QLineEdit(self._time_row_widget)
        self._time_end_input.setObjectName("dpInput")
        self._time_end_input.setFixedHeight(32)
        time_row.addWidget(self._time_start_input, 1)
        time_row.addWidget(self._time_sep_lbl, 0)
        time_row.addWidget(self._time_end_input, 1)

        self._split_chapters_check = QCheckBox("", self._body)

        self._body_layout.addWidget(self._format_label)
        self._body_layout.addWidget(self._format_combo)
        self._body_layout.addWidget(self._sub_label)
        self._body_layout.addWidget(self._sub_combo)
        self._body_layout.addWidget(self._sub_lang_label)
        self._body_layout.addWidget(self._sub_lang_combo)
        self._body_layout.addWidget(self._time_label)
        self._body_layout.addWidget(self._time_row_widget)
        self._body_layout.addWidget(self._split_chapters_check)

        self._items_label = QLabel("", self._body)
        self._items_label.setObjectName("dpFieldLabel")
        self._items_list = QListWidget(self._body)
        self._items_list.setObjectName("dpList")
        self._items_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._items_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._items_list.setSpacing(2)
        self._items_list.itemClicked.connect(self._on_list_item_clicked)
        self._body_layout.addWidget(self._items_label)
        self._body_layout.addWidget(self._items_list)
        self._update_items_list_visibility()

        self._mse_card = QFrame(self._body)
        self._mse_card.setObjectName("dpCard")
        mse_layout = QVBoxLayout(self._mse_card)
        mse_layout.setContentsMargins(12, 10, 12, 10)
        mse_layout.setSpacing(6)
        self._mse_title_lbl = QLabel("", self._mse_card)
        self._mse_title_lbl.setObjectName("dpCardTitle")
        self._mse_stats_lbl = QLabel("", self._mse_card)
        self._mse_stats_lbl.setObjectName("dpCardSub")
        self._mse_stats_lbl.setWordWrap(True)
        self._mse_stats_lbl.setMinimumWidth(0)
        self._mse_stats_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        mse_btn_row = QHBoxLayout()
        mse_btn_row.setContentsMargins(0, 2, 0, 0)
        mse_btn_row.setSpacing(6)
        self._mse_toggle_btn = QPushButton("", self._mse_card)
        self._mse_toggle_btn.setObjectName("dpSecBtn")
        self._mse_toggle_btn.setFixedHeight(30)
        self._mse_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._mse_toggle_btn.clicked.connect(self._on_mse_toggle_clicked)
        self._mse_cancel_btn = QPushButton("", self._mse_card)
        self._mse_cancel_btn.setObjectName("dpSecBtn")
        self._mse_cancel_btn.setFixedHeight(30)
        self._mse_cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._mse_cancel_btn.clicked.connect(self.mse_capture_cancel_requested.emit)
        self._mse_cancel_btn.hide()
        mse_btn_row.addWidget(self._mse_toggle_btn, 1)
        mse_btn_row.addWidget(self._mse_cancel_btn, 0)
        mse_layout.addWidget(self._mse_title_lbl)
        mse_layout.addWidget(self._mse_stats_lbl)
        mse_layout.addLayout(mse_btn_row)
        self._body_layout.addWidget(self._mse_card)

        self._dest_label = QLabel("", self._body)
        self._dest_label.setObjectName("dpFieldLabel")
        self._body_layout.addWidget(self._dest_label)

        seg_bar = QFrame(self._body)
        seg_bar.setObjectName("dpSegBar")
        seg_layout = QHBoxLayout(seg_bar)
        seg_layout.setContentsMargins(3, 3, 3, 3)
        seg_layout.setSpacing(4)
        self._dest_cloud_btn = QPushButton("", seg_bar)
        self._dest_cloud_btn.setObjectName("dpSegBtn")
        self._dest_cloud_btn.setFixedHeight(30)
        self._dest_cloud_btn.setIconSize(QSize(13, 13))
        self._dest_cloud_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._dest_cloud_btn.clicked.connect(lambda: self._set_save_mode("cloud"))

        self._dest_local_btn = QPushButton("", seg_bar)
        self._dest_local_btn.setObjectName("dpSegBtn")
        self._dest_local_btn.setFixedHeight(30)
        self._dest_local_btn.setIconSize(QSize(13, 13))
        self._dest_local_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._dest_local_btn.clicked.connect(lambda: self._set_save_mode("local"))
        seg_layout.addWidget(self._dest_cloud_btn, 1)
        seg_layout.addWidget(self._dest_local_btn, 1)
        self._body_layout.addWidget(seg_bar)

        self._cloud_dest_widget = QWidget(self._body)
        cloud_row = QHBoxLayout(self._cloud_dest_widget)
        cloud_row.setContentsMargins(0, 0, 0, 0)
        cloud_row.setSpacing(8)
        self._cloud_path_card = _ClickablePathCard(self._cloud_dest_widget)
        self._cloud_path_card.setObjectName("dpPathCard")
        self._cloud_path_card.setFixedHeight(34)
        self._cloud_path_card.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cloud_path_card.clicked.connect(self._open_cloud_folder_picker)
        cp_layout = QHBoxLayout(self._cloud_path_card)
        cp_layout.setContentsMargins(10, 0, 10, 0)
        cp_layout.setSpacing(7)
        self._cloud_path_icon = QLabel(self._cloud_path_card)
        self._cloud_path_lbl = QLabel("TDrive", self._cloud_path_card)
        self._cloud_path_lbl.setObjectName("dpPathText")
        self._cloud_path_lbl.setMinimumWidth(0)
        cp_layout.addWidget(self._cloud_path_icon, 0)
        cp_layout.addWidget(self._cloud_path_lbl, 1)

        self._choose_cloud_btn = QPushButton("", self._cloud_dest_widget)
        self._choose_cloud_btn.setObjectName("dpSecBtn")
        self._choose_cloud_btn.setFixedHeight(34)
        self._choose_cloud_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._choose_cloud_btn.clicked.connect(self._open_cloud_folder_picker)
        cloud_row.addWidget(self._cloud_path_card, 1)
        cloud_row.addWidget(self._choose_cloud_btn, 0)
        self._body_layout.addWidget(self._cloud_dest_widget)

        self._local_dest_widget = QWidget(self._body)
        local_row = QHBoxLayout(self._local_dest_widget)
        local_row.setContentsMargins(0, 0, 0, 0)
        local_row.setSpacing(8)
        self._local_path_input = QLineEdit(self._local_dest_widget)
        self._local_path_input.setObjectName("dpInput")
        self._local_path_input.setFixedHeight(34)
        self._browse_local_btn = QPushButton("", self._local_dest_widget)
        self._browse_local_btn.setObjectName("dpSecBtn")
        self._browse_local_btn.setFixedHeight(34)
        self._browse_local_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._browse_local_btn.clicked.connect(self._on_browse_local_clicked)
        local_row.addWidget(self._local_path_input, 1)
        local_row.addWidget(self._browse_local_btn, 0)
        self._body_layout.addWidget(self._local_dest_widget)
        self._local_dest_widget.hide()

        self._body_layout.addStretch(1)

        self._scroll.setWidget(self._body)
        root.addWidget(self._scroll, 1)

        footer = QFrame(self)
        footer.setObjectName("dpFooter")
        f_layout = QHBoxLayout(footer)
        f_layout.setContentsMargins(16, 12, 16, 14)
        self._submit_btn = QPushButton("", footer)
        self._submit_btn.setObjectName("dpPrimaryBtn")
        self._submit_btn.setFixedHeight(38)
        self._submit_btn.setIconSize(QSize(14, 14))
        self._submit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._submit_btn.clicked.connect(self._on_submit)
        f_layout.addWidget(self._submit_btn)
        root.addWidget(footer)

    def _init_default_local_dir(self) -> None:
        sm = SettingsManager()
        saved = str(sm.get("lastLocalIngestPath", "") or sm.get("defaultDownloadPath", "") or "").strip()
        default_dir = saved or str(Path.home() / "Downloads")
        self._local_path_input.setText(default_dir)
        set_styled_tooltip(self._local_path_input, default_dir, placement="top")

    def _restore_saved_ingest_prefs(self, sm: SettingsManager) -> None:
        sub_mode = str(sm.get("lastIngestSubtitleMode", "") or "").strip()
        if sub_mode in ("none", "embed", "external_srt"):
            idx = self._sub_combo.findData(sub_mode)
            if idx >= 0:
                self._sub_combo.setCurrentIndex(idx)
        split_val = sm.get("lastIngestSplitChapters", False)
        split_on = (split_val.lower() in ("true", "1", "yes")) if isinstance(split_val, str) else bool(split_val)
        self._split_chapters_check.setChecked(split_on)
        self._update_track_mode_ui()
        self._update_save_mode_ui()

    def eventFilter(self, watched, event) -> bool:
        if watched is getattr(self, "_scroll", None).viewport() and event.type() == QEvent.Type.Resize:
            # Clamp dpBody strictly to viewport width so unbroken URLs can never push controls off-screen
            self._body.setMaximumWidth(max(120, self._scroll.viewport().width()))
            self._update_cloud_path_display()
        elif watched is self._cloud_path_card and event.type() == QEvent.Type.Resize:
            self._update_cloud_path_display()
        return super().eventFilter(watched, event)

    @staticmethod
    def _format_display_url(url: str) -> str:
        clean = str(url or "").strip()
        if not clean:
            return ""
        truncated = f"{clean[:157]}..." if len(clean) > 160 else clean
        for sep in ("/", "?", "&", "=", "_", "-"):
            truncated = truncated.replace(sep, f"{sep}\u200b")
        return truncated

    def _set_display_url(self, full_url: str, display_override: Optional[str] = None) -> None:
        clean = str(full_url or "").strip()
        text = display_override if display_override is not None else self._format_display_url(clean)
        self._media_url_lbl.setText(text)
        set_styled_tooltip(self._media_url_lbl, clean, placement="top")

    def _set_default_filename(self, raw_title: str, force: bool = False) -> None:
        if force or not self._filename_user_edited:
            self._filename_input.setText(_sanitize_filename_input(raw_title))
            self._filename_input.setCursorPosition(0)

    def _set_filename_visible(self, visible: bool) -> None:
        self._filename_label.setVisible(visible)
        self._filename_input.setVisible(visible)

    def _set_save_mode(self, mode: str) -> None:
        normalized = "local" if str(mode or "").lower() == "local" else "cloud"
        self._save_mode = normalized
        self._update_save_mode_ui()

    def _set_track_mode(self, mode: str) -> None:
        normalized = str(mode or "av").strip().lower()
        if normalized not in ("av", "audio", "video"):
            normalized = "av"
        if normalized == self._track_mode:
            self._update_track_mode_ui()
            return
        self._track_mode = normalized
        self._update_track_mode_ui()
        self._populate_format_combo()

    def _update_track_mode_ui(self) -> None:
        is_stream = self._current_strategy == "memory_stream"
        self._track_mode_label.setVisible(not is_stream)
        self._track_mode_bar.setVisible(not is_stream)
        btn_map = {
            "av": self._track_av_btn,
            "audio": self._track_audio_btn,
            "video": self._track_video_btn,
        }
        for key, btn in btn_map.items():
            btn.setProperty("active", self._track_mode == key)
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        show_subs = (not is_stream) and (self._track_mode == "av")
        self._sub_label.setVisible(show_subs)
        self._sub_combo.setVisible(show_subs)
        sub_mode_val = str(self._sub_combo.currentData() or "none")
        show_sub_langs = show_subs and (sub_mode_val != "none") and (self._sub_lang_combo.count() > 0)
        self._sub_lang_label.setVisible(show_sub_langs)
        self._sub_lang_combo.setVisible(show_sub_langs)
        show_clip_opts = (not is_stream) and (not bool(self._batch_urls))
        self._time_label.setVisible(show_clip_opts)
        self._time_row_widget.setVisible(show_clip_opts)
        self._split_chapters_check.setVisible(show_clip_opts)

    def _update_save_mode_ui(self) -> None:
        is_cloud = self._save_mode == "cloud"
        self._dest_cloud_btn.setProperty("active", is_cloud)
        self._dest_local_btn.setProperty("active", not is_cloud)
        for btn in (self._dest_cloud_btn, self._dest_local_btn):
            btn.style().unpolish(btn)
            btn.style().polish(btn)

        self._cloud_dest_widget.setVisible(is_cloud)
        self._local_dest_widget.setVisible(not is_cloud)
        if is_cloud:
            self._submit_btn.setText(get_localized_text("browser.btn_save_to_drive", "Save to Cloud Drive"))
            self._submit_btn.setIcon(get_svg_icon("cloud", "#FFFFFF", 14))
        else:
            self._submit_btn.setText(get_localized_text("browser.btn_save_local", "Save Directly to Disk"))
            self._submit_btn.setIcon(get_svg_icon("download", "#FFFFFF", 14))
        self._update_seg_icons()

    def _update_seg_icons(self) -> None:
        is_dark = self._theme == "dark"
        is_cloud = self._save_mode == "cloud"
        active_fg = "#4F86E8" if is_dark else "#2563EB"
        idle_fg = "#909AA8" if is_dark else "#475569"
        self._dest_cloud_btn.setIcon(get_svg_icon("cloud", active_fg if is_cloud else idle_fg, 13))
        self._dest_local_btn.setIcon(get_svg_icon("folder", active_fg if not is_cloud else idle_fg, 13))

    def _update_cloud_path_display(self) -> None:
        full_path = build_folder_path_str(self._folders, self._selected_folder_id)
        avail_w = max(80, self._cloud_path_lbl.width() if self._cloud_path_lbl.width() > 20 else 180)
        elided = QFontMetrics(self._cloud_path_lbl.font()).elidedText(full_path, Qt.TextElideMode.ElideMiddle, avail_w)
        self._cloud_path_lbl.setText(elided)
        set_styled_tooltip(self._cloud_path_card, full_path, placement="top")

    def _open_cloud_folder_picker(self) -> None:
        dlg = CloudFolderPickerDialog(
            folders=self._folders,
            selected_folder_id=self._selected_folder_id,
            theme=self._theme,
            parent=self.window() or self,
        )
        dlg.folder_create_requested.connect(self.folder_create_requested.emit)
        self._active_folder_dialog = dlg
        try:
            if dlg.exec() == QDialog.DialogCode.Accepted:
                chosen = dlg.selected_folder_id()
                if chosen is not None:
                    self._selected_folder_id = int(chosen)
                    self._update_cloud_path_display()
        finally:
            self._active_folder_dialog = None
            dlg.deleteLater()

    def _on_browse_local_clicked(self) -> None:
        title = get_localized_text("browser.dialog_select_local_dir", "Select Local Destination Folder")
        current = self._get_local_dir()
        chosen = QFileDialog.getExistingDirectory(self.window() or self, title, current)
        if chosen:
            norm = str(Path(chosen))
            self._local_path_input.setText(norm)
            set_styled_tooltip(self._local_path_input, norm, placement="top")
            SettingsManager().set("lastLocalIngestPath", norm)

    def _get_local_dir(self) -> str:
        raw = str(self._local_path_input.text() or "").strip()
        if raw:
            return raw
        return str(Path.home() / "Downloads")

    @staticmethod
    def _infer_strategy(url: str, explicit: str = "") -> str:
        clean_explicit = str(explicit or "").strip()
        if clean_explicit:
            return clean_explicit
        lower = str(url or "").lower()
        path = (urlparse(lower).path or "")
        if any(hint in path or hint in lower for hint in _HLS_OR_DASH_HINTS):
            return "sniffed_hls"
        if IngestUrlRouter.classify(url).get("is_direct_file"):
            return "memory_stream"
        return "ytdlp_mux"

    @staticmethod
    def _format_strategy_badge(strategy: str) -> str:
        mapping = {
            "ytdlp_mux": get_localized_text("browser.strategy_ytdlp", "yt-dlp Media"),
            "memory_stream": get_localized_text("browser.strategy_stream", "Direct Stream"),
            "sniffed_hls": get_localized_text("browser.strategy_hls", "HLS / DASH Stream"),
            "batch": get_localized_text("browser.strategy_batch", "Batch Queue"),
        }
        return mapping.get(strategy, strategy)

    def _update_strategy_badge(self, strategy: str) -> None:
        self._current_strategy = str(strategy or "").strip()
        if self._current_strategy:
            self._strategy_badge.setText(self._format_strategy_badge(self._current_strategy))
            self._strategy_badge.show()
        else:
            self._strategy_badge.clear()
            self._strategy_badge.hide()
        self._update_track_mode_ui()

    def _track_option_labels(self) -> Dict[str, str]:
        return {
            "best_av": get_localized_text("browser.best_video_audio", "Best Video + Audio (Auto)"),
            "best_audio": get_localized_text("browser.best_audio_only", "Best Audio Only"),
            "best_video": get_localized_text("browser.best_video_only", "Best Video Only (Muted)"),
        }

    def _populate_format_combo(self) -> None:
        self._format_combo.clear()
        formats = self._parsed_meta.get("formats") or []
        if self._current_strategy == "memory_stream":
            self._ensure_default_format_option("memory_stream")
            return
        if formats:
            options = build_format_options(formats, track_mode=self._track_mode, labels=self._track_option_labels())
            for opt in options:
                self._format_combo.addItem(opt["label"], opt)
        else:
            self._ensure_default_format_option(self._current_strategy or "ytdlp_mux")

    def _ensure_default_format_option(self, strategy: str = "") -> None:
        if self._format_combo.count() > 0:
            return
        if strategy == "memory_stream":
            spec = {
                "label": get_localized_text("browser.default_stream", "Default Stream"),
                "format_id": "best",
                "vcodec": "avc1",
                "acodec": "mp4a",
                "track_mode": "av",
                "estimated_bytes": 0,
            }
            self._format_combo.addItem(spec["label"], spec)
            return
        labels = self._track_option_labels()
        mode = self._track_mode
        if mode == "audio":
            spec = {
                "label": labels["best_audio"],
                "format_id": "bestaudio[ext=m4a]/bestaudio/best",
                "vcodec": "none",
                "acodec": "mp4a",
                "track_mode": "audio",
                "estimated_bytes": 0,
            }
        elif mode == "video":
            spec = {
                "label": labels["best_video"],
                "format_id": "bestvideo/best",
                "vcodec": "avc1",
                "acodec": "none",
                "track_mode": "video",
                "estimated_bytes": 0,
            }
        elif strategy in ("ytdlp_mux", "sniffed_hls", "batch", ""):
            spec = {
                "label": labels["best_av"],
                "format_id": "bestvideo+bestaudio/best",
                "vcodec": "avc1",
                "acodec": "mp4a",
                "track_mode": "av",
                "estimated_bytes": 0,
            }
        else:
            spec = {
                "label": get_localized_text("browser.default_stream", "Default Stream"),
                "format_id": "best",
                "vcodec": "avc1",
                "acodec": "mp4a",
                "track_mode": "av",
                "estimated_bytes": 0,
            }
        self._format_combo.addItem(spec["label"], spec)

    def _selected_format_spec(self) -> Dict[str, Any]:
        data = self._format_combo.currentData()
        if isinstance(data, dict):
            return dict(data)
        mode = self._track_mode if self._current_strategy != "memory_stream" else "av"
        fallback_fid = str(data or ("bestaudio[ext=m4a]/bestaudio/best" if mode == "audio" else ("bestvideo/best" if mode == "video" else "bestvideo+bestaudio/best")))
        return {
            "format_id": fallback_fid,
            "vcodec": "none" if mode == "audio" else "avc1",
            "acodec": "none" if mode == "video" else "mp4a",
            "track_mode": mode,
            "estimated_bytes": 0,
        }

    def _update_items_list_visibility(self) -> None:
        count = self._items_list.count()
        has_items = count > 0
        self._items_label.setVisible(has_items)
        self._items_list.setVisible(has_items)
        if has_items:
            self._items_list.setFixedHeight(min(136, max(42, count * 30 + 10)))

    def reset_source(self) -> None:
        """Reset panel back to empty-source defaults when switching to a blank tab."""
        self._is_parsing = False
        self._parsed_meta = {}
        self._candidates = []
        self._batch_urls = []
        self._batch_entries = []
        self._current_url = ""
        self._track_mode = "av"
        self._dup_file_name = ""
        self._filename_user_edited = False
        self._time_start_input.clear()
        self._time_end_input.clear()
        self._sub_lang_combo.clear()
        self._dup_banner.hide()
        self._drm_banner.hide()
        self.clear_tool_status()
        self._media_title_lbl.setText(get_localized_text("browser.panel_empty_title", "No active media source"))
        self._set_display_url("")
        self._set_filename_visible(True)
        self._set_default_filename("", force=True)
        self._update_strategy_badge("")
        self._populate_format_combo()
        self._items_list.clear()
        self._update_items_list_visibility()

    def show_parsing_state(self, url: str, title: str = "") -> None:
        """Display immediate resolving feedback while yt-dlp parses tracks in background."""
        clean_url = str(url or "").strip()
        url_changed = clean_url != self._current_url
        if url_changed:
            self._filename_user_edited = False
            self._time_start_input.clear()
            self._time_end_input.clear()
        self._is_parsing = True
        self._parsed_meta = {}
        self._batch_urls = []
        self._batch_entries = []
        self._sub_lang_combo.clear()
        self._current_url = clean_url
        self._dup_file_name = ""
        self._dup_banner.hide()
        self._media_title_lbl.setText(
            str(title or "").strip() or get_localized_text("browser.parsing_media", "Parsing formats and tracks...")
        )
        self._set_filename_visible(True)
        self._set_default_filename(str(title or ""), force=url_changed)
        self._update_strategy_badge(self._infer_strategy(self._current_url, "ytdlp_mux"))
        self._set_display_url(self._current_url)
        self._populate_format_combo()
        if self._tool_banner.isHidden() or self._tool_banner.property("state") == "error":
            self.set_tool_status(
                get_localized_text("browser.parsing_media", "Parsing formats and tracks..."),
                is_error=False,
            )

    def retranslate_ui(self) -> None:
        """Refresh all panel headings, labels, destination toggles, and dropdowns from active locale."""
        self._header_title.setText(get_localized_text("browser.panel_title", "Media Ingest & Sniffer"))
        set_styled_tooltip(
            self._parse_page_btn,
            get_localized_text("browser.tooltip_parse_page", "Parse current page formats & tracks"),
            placement="bottom",
        )
        if not self._current_url and not self._batch_urls:
            self._media_title_lbl.setText(get_localized_text("browser.panel_empty_title", "No active media source"))
        if self._current_strategy:
            self._strategy_badge.setText(self._format_strategy_badge(self._current_strategy))
        self._filename_label.setText(get_localized_text("browser.panel_filename_label", "File Name"))
        self._filename_input.setPlaceholderText(
            get_localized_text("browser.panel_filename_placeholder", "Custom file name (optional, defaults to media title)...")
        )
        self._track_mode_label.setText(get_localized_text("browser.panel_track_mode_label", "Download Mode"))
        self._track_av_btn.setText(get_localized_text("browser.track_mode_av", "Video + Audio"))
        self._track_audio_btn.setText(get_localized_text("browser.track_mode_audio", "Audio Only"))
        self._track_video_btn.setText(get_localized_text("browser.track_mode_video", "Video Only"))
        self._format_label.setText(get_localized_text("browser.panel_quality_label", "Quality & Track Selection"))
        self._sub_label.setText(get_localized_text("browser.panel_subtitles_label", "Subtitles"))
        self._sub_lang_label.setText(get_localized_text("browser.panel_subtitle_lang_label", "Subtitle Language"))
        self._time_label.setText(get_localized_text("browser.panel_time_range_label", "Clip Time Range (Optional)"))
        self._time_start_input.setPlaceholderText(get_localized_text("browser.time_start_placeholder", "Start e.g. 00:00"))
        self._time_end_input.setPlaceholderText(get_localized_text("browser.time_end_placeholder", "End e.g. 01:30"))
        self._split_chapters_check.setText(get_localized_text("browser.split_chapters", "Split output by chapters"))
        self._items_label.setText(get_localized_text("browser.panel_streams_label", "Detected Streams & Batch Items"))
        self._mse_title_lbl.setText(get_localized_text("browser.mse_capture_title", "MSE Lossless Buffer Capture"))
        self._mse_cancel_btn.setText(get_localized_text("browser.mse_capture_cancel", "Cancel"))
        self._refresh_mse_card_ui()
        self._dest_label.setText(get_localized_text("browser.panel_destination_label", "Destination"))
        self._dest_cloud_btn.setText(get_localized_text("browser.dest_cloud", "TDrive Cloud"))
        self._dest_local_btn.setText(get_localized_text("browser.dest_local", "Local Folder"))
        self._choose_cloud_btn.setText(get_localized_text("browser.btn_choose_folder", "Choose Path"))
        self._browse_local_btn.setText(get_localized_text("browser.btn_browse_local", "Browse"))
        self._tool_retry_btn.setText(get_localized_text("browser.btn_retry_tools", "Retry"))
        self._dup_check.setText(get_localized_text("browser.duplicate_reingest", "Re-ingest duplicate anyway"))
        if self._dup_file_name:
            self._dup_label.setText(
                get_localized_text("browser.duplicate_warning", "Already saved in cloud drive as '{name}'.").replace(
                    "{name}", self._dup_file_name
                )
            )
        prev_sub = self._sub_combo.currentData() or "none"
        self._sub_combo.clear()
        self._sub_combo.addItem(get_localized_text("dialog.subtitle_none", "None (video/audio only)"), "none")
        self._sub_combo.addItem(get_localized_text("dialog.subtitle_embed", "Embed subtitles losslessly"), "embed")
        self._sub_combo.addItem(get_localized_text("dialog.subtitle_external_srt", "Save external SRT files"), "external_srt")
        sub_idx = self._sub_combo.findData(prev_sub)
        if sub_idx >= 0:
            self._sub_combo.setCurrentIndex(sub_idx)
        self._update_track_mode_ui()
        self._populate_format_combo()
        self._update_save_mode_ui()
        if self._active_folder_dialog is not None:
            self._active_folder_dialog.retranslate_ui()

    def set_folders(self, folders: List[Dict[str, Any]], default_folder_id: Optional[int] = None) -> None:
        self._folders = [dict(f) for f in (folders or []) if isinstance(f, dict) and f.get("id") is not None]
        known = {int(f["id"]) for f in self._folders}
        if self._selected_folder_id is None or self._selected_folder_id not in known:
            if default_folder_id is not None and int(default_folder_id) in known:
                self._selected_folder_id = int(default_folder_id)
            else:
                root_rows = [f for f in self._folders if f.get("parent_id") is None]
                self._selected_folder_id = (
                    int(root_rows[0]["id"]) if root_rows else (int(self._folders[0]["id"]) if self._folders else None)
                )
        self._update_cloud_path_display()
        if self._active_folder_dialog is not None:
            self._active_folder_dialog.set_folders(self._folders, selected_folder_id=self._selected_folder_id)

    def set_drm_warning(self, message: str) -> None:
        clean = str(message or "").strip()
        if clean:
            self._drm_banner.setText(clean)
            self._drm_banner.show()
        else:
            self._drm_banner.hide()

    def set_tool_status(self, message: str, is_error: bool = False) -> None:
        """Display forced component download progress or failure notice inside the panel."""
        clean = str(message or "").strip()
        if not clean:
            self.clear_tool_status()
            return
        self._tool_banner.setProperty("state", "error" if is_error else "info")
        self._tool_banner.style().unpolish(self._tool_banner)
        self._tool_banner.style().polish(self._tool_banner)
        self._tool_banner_lbl.setText(clean)
        self._tool_retry_btn.setVisible(bool(is_error))
        self._tool_banner.show()

    def clear_tool_status(self) -> None:
        """Hide the runtime engine status banner once yt-dlp and FFmpeg are ready."""
        self._tool_retry_btn.hide()
        self._tool_banner.hide()

    @staticmethod
    def _format_mse_bytes(size: int) -> str:
        val = max(0, int(size or 0))
        if val >= 1024 ** 2:
            return f"{val / (1024 ** 2):.1f} MB"
        if val >= 1024:
            return f"{val / 1024:.0f} KB"
        return f"{val} B"

    def _refresh_mse_card_ui(self) -> None:
        if self._mse_active:
            self._mse_toggle_btn.setText(get_localized_text("browser.mse_capture_stop_save", "Stop & Save Capture"))
            self._mse_cancel_btn.show()
            if self._mse_note:
                self._mse_stats_lbl.setText(self._mse_note)
            elif self._mse_total_bytes > 0:
                msg = (
                    get_localized_text(
                        "browser.mse_capture_stats",
                        "Capturing · Video {video} / Audio {audio} (Total {total})",
                    )
                    .replace("{video}", self._format_mse_bytes(self._mse_video_bytes))
                    .replace("{audio}", self._format_mse_bytes(self._mse_audio_bytes))
                    .replace("{total}", self._format_mse_bytes(self._mse_total_bytes))
                )
                self._mse_stats_lbl.setText(msg)
            else:
                self._mse_stats_lbl.setText(
                    get_localized_text(
                        "browser.mse_capture_waiting",
                        "Capturing · Waiting for playback buffer segments...",
                    )
                )
        else:
            self._mse_toggle_btn.setText(get_localized_text("browser.mse_capture_start", "Start Buffer Capture"))
            self._mse_cancel_btn.hide()
            self._mse_stats_lbl.setText(
                self._mse_note
                or get_localized_text(
                    "browser.mse_capture_idle_hint",
                    "For unparseable non-DRM streams: start capture, play the video, then save.",
                )
            )

    def set_mse_capture_state(
        self,
        active: bool,
        video_bytes: int = 0,
        audio_bytes: int = 0,
        total_bytes: int = 0,
        note: str = "",
    ) -> None:
        """Update the MSE lossless buffer capture card status and captured byte counters."""
        self._mse_active = bool(active)
        self._mse_video_bytes = max(0, int(video_bytes or 0))
        self._mse_audio_bytes = max(0, int(audio_bytes or 0))
        self._mse_total_bytes = max(0, int(total_bytes or 0))
        self._mse_note = str(note or "").strip()
        self._refresh_mse_card_ui()

    def _on_mse_toggle_clicked(self) -> None:
        if not self._mse_active:
            self.mse_capture_start_requested.emit()
            return
        folder_id = self._selected_folder_id if self._save_mode == "cloud" else None
        local_dir = self._get_local_dir() if self._save_mode == "local" else None
        if local_dir:
            SettingsManager().set("lastLocalIngestPath", local_dir)
        custom_title = _sanitize_filename_input(self._filename_input.text()) if self._filename_input.isVisible() else ""
        fallback_title = str(self._parsed_meta.get("title") or self._media_title_lbl.text() or "captured_stream")
        self.mse_capture_save_requested.emit({
            "save_mode": self._save_mode,
            "target_folder_id": folder_id,
            "local_dir": local_dir,
            "title": custom_title or fallback_title,
        })

    def show_parsed_result(self, meta: Dict[str, Any]) -> None:
        self._is_parsing = False
        if meta.get("success") is False and meta.get("error_code") in (
            ErrorCode.COMPONENT_MISSING,
            ErrorCode.COMPONENT_DOWNLOAD_FAILED,
            ErrorCode.COMPONENT_VERIFY_FAILED,
        ):
            self.set_tool_status(
                get_localized_text(
                    "browser.tools_missing_error",
                    "Failed to download yt-dlp or FFmpeg. Check network or GitHub runtime-assets and retry.",
                ),
                is_error=True,
            )
        elif meta.get("success") is False:
            self.set_tool_status(
                get_localized_text(
                    "browser.parse_failed_notice",
                    "Could not load individual quality options. Retry or download with default Best quality.",
                ),
                is_error=True,
            )
        elif meta.get("success") is True:
            self.clear_tool_status()
        clean_url = str(meta.get("url") or "")
        url_changed = clean_url != self._current_url
        if url_changed:
            self._filename_user_edited = False
        self._parsed_meta = dict(meta or {})
        self._batch_urls = []
        self._current_url = clean_url
        title_str = str(meta.get("title") or self._current_url or get_localized_text("browser.panel_empty_title", "Media"))
        self._media_title_lbl.setText(title_str)
        self._set_filename_visible(True)
        self._set_default_filename(str(meta.get("title") or ""))
        strat = self._infer_strategy(self._current_url, str(meta.get("strategy") or ""))
        self._update_strategy_badge(strat)
        self._set_display_url(self._current_url)

        dup = meta.get("duplicate")
        if isinstance(dup, dict) and dup.get("file_name"):
            self._dup_file_name = str(dup["file_name"])
            self._dup_label.setText(
                get_localized_text("browser.duplicate_warning", "Already saved in cloud drive as '{name}'.").replace(
                    "{name}", self._dup_file_name
                )
            )
            self._dup_check.setChecked(False)
            self._dup_banner.show()
        else:
            self._dup_file_name = ""
            self._dup_banner.hide()

        self._populate_format_combo()
        self._populate_subtitle_lang_combo(meta)

        entries = meta.get("entries") or []
        self._items_list.clear()
        for entry in entries:
            it = QListWidgetItem(str(entry.get("title") or entry.get("url") or "Item"))
            it.setCheckState(Qt.CheckState.Checked)
            it.setData(Qt.ItemDataRole.UserRole, entry.get("url") or "")
            it.setData(Qt.ItemDataRole.UserRole + 2, dict(entry))
            self._items_list.addItem(it)
        self._update_items_list_visibility()
        self._update_track_mode_ui()

        if meta.get("default_folder_id") is not None:
            known = {int(f["id"]) for f in self._folders}
            if not known or int(meta["default_folder_id"]) in known:
                self._selected_folder_id = int(meta["default_folder_id"])
                self._update_cloud_path_display()

    def show_sniffed_candidates(self, candidates: List[Dict[str, Any]]) -> None:
        self._candidates = list(candidates or [])
        self._batch_urls = []
        self._items_list.clear()
        for cand in self._candidates:
            url = str(cand.get("url") or "")
            label = str(cand.get("label") or url)
            if cand.get("is_drm"):
                label = f"[DRM] {label}"
            strat = self._infer_strategy(url, str(cand.get("strategy") or ""))
            it = QListWidgetItem(label)
            it.setData(Qt.ItemDataRole.UserRole, url)
            it.setData(Qt.ItemDataRole.UserRole + 1, strat)
            self._items_list.addItem(it)
        self._update_items_list_visibility()

        if not self._candidates:
            return
        if not self._is_parsing and (not self._current_url or not self._parsed_meta):
            first = self._candidates[0]
            first_url = str(first.get("url") or "")
            url_changed = first_url != self._current_url
            if url_changed:
                self._filename_user_edited = False
            first_strat = self._infer_strategy(first_url, str(first.get("strategy") or ""))
            self._current_url = first_url
            title_str = str(first.get("label") or get_localized_text("browser.sniffed_media_default", "Sniffed Media"))
            self._media_title_lbl.setText(title_str)
            self._set_filename_visible(True)
            self._set_default_filename(str(first.get("label") or ""))
            self._update_strategy_badge(first_strat)
            self._set_display_url(self._current_url)
            self._populate_format_combo()

    def _populate_subtitle_lang_combo(self, meta: Dict[str, Any]) -> None:
        self._sub_lang_combo.clear()
        entries = list(meta.get("subtitle_entries") or [])
        if not entries:
            for code in (meta.get("subtitles") or []):
                entries.append({"lang": str(code), "is_auto": False})
        if not entries:
            return
        self._sub_lang_combo.addItem(
            get_localized_text("browser.subtitle_lang_all", "All / Best Available"), ""
        )
        auto_tag = get_localized_text("browser.subtitle_auto_tag", "Auto")
        saved_langs = SettingsManager().get("lastIngestSubtitleLangs", []) or []
        preferred = str(saved_langs[0]).strip() if saved_langs else ""
        for item in entries:
            code = str(item.get("lang") or "").strip()
            if not code:
                continue
            lbl = f"{code} [{auto_tag}]" if item.get("is_auto") else code
            self._sub_lang_combo.addItem(lbl, code)
        if preferred:
            idx = self._sub_lang_combo.findData(preferred)
            if idx >= 0:
                self._sub_lang_combo.setCurrentIndex(idx)

    def _resolve_selected_subtitle_langs(self) -> List[str]:
        val = str(self._sub_lang_combo.currentData() or "").strip()
        if val:
            return [val]
        manual = [str(x) for x in (self._parsed_meta.get("subtitles") or []) if x]
        if manual:
            return manual[:3]
        auto = [str(x) for x in (self._parsed_meta.get("auto_subtitles") or []) if x]
        return auto[:2]

    def _resolve_folder_id_by_name(self, folder_spec: str) -> Optional[int]:
        name = str(folder_spec or "").strip()
        if not name:
            return None
        for f in self._folders:
            if str(f.get("name") or "").strip().lower() == name.lower():
                return int(f["id"])
        return None

    def show_batch_urls(self, urls_or_entries: List[Any]) -> None:
        self._is_parsing = False
        normalized_entries: List[Dict[str, str]] = []
        for item in (urls_or_entries or []):
            if isinstance(item, dict):
                u = str(item.get("url") or "").strip()
                if u:
                    normalized_entries.append({
                        "url": u,
                        "folder": str(item.get("folder") or "").strip(),
                        "filename": str(item.get("filename") or "").strip(),
                    })
            else:
                u = str(item or "").strip()
                if u:
                    normalized_entries.append({"url": u, "folder": "", "filename": ""})

        self._batch_entries = normalized_entries
        self._batch_urls = [e["url"] for e in normalized_entries]
        self._parsed_meta = {}
        self._sub_lang_combo.clear()
        self._current_url = self._batch_urls[0] if self._batch_urls else ""
        self._filename_user_edited = False
        self._media_title_lbl.setText(
            get_localized_text("browser.batch_queue_title", "Batch Queue ({count} URLs)").replace(
                "{count}", str(len(self._batch_urls))
            )
        )
        self._set_filename_visible(False)
        self._update_strategy_badge("batch")
        preview = "\n".join(self._format_display_url(u) for u in self._batch_urls[:4])
        self._set_display_url("\n".join(self._batch_urls[:6]), display_override=preview)
        self._populate_format_combo()
        self._items_list.clear()
        for entry in self._batch_entries:
            label = entry["url"]
            if entry["filename"] or entry["folder"]:
                meta_tags = " · ".join(p for p in (entry["folder"], entry["filename"]) if p)
                label = f"{entry['url']} ({meta_tags})"
            it = QListWidgetItem(label)
            it.setCheckState(Qt.CheckState.Checked)
            it.setData(Qt.ItemDataRole.UserRole, entry["url"])
            it.setData(Qt.ItemDataRole.UserRole + 2, dict(entry))
            self._items_list.addItem(it)
        self._update_items_list_visibility()
        self._update_track_mode_ui()

    def _on_list_item_clicked(self, item: QListWidgetItem) -> None:
        url = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if url and not self._batch_urls:
            self._is_parsing = False
            strat = self._infer_strategy(url, str(item.data(Qt.ItemDataRole.UserRole + 1) or ""))
            self._current_url = url
            self._filename_user_edited = False
            self._set_display_url(url)
            self._media_title_lbl.setText(item.text())
            self._set_filename_visible(True)
            self._set_default_filename(item.text(), force=True)
            already_parsed = url == str(self._parsed_meta.get("url") or "")
            if not already_parsed:
                self._parsed_meta = {}
            self._update_strategy_badge(strat)
            self._populate_format_combo()
            if strat != "memory_stream" and not already_parsed:
                self.parse_url_requested.emit(url, item.text())

    def _on_submit(self) -> None:
        folder_id = self._selected_folder_id if self._save_mode == "cloud" else None
        local_dir = self._get_local_dir() if self._save_mode == "local" else None
        if local_dir:
            SettingsManager().set("lastLocalIngestPath", local_dir)

        spec = self._selected_format_spec()
        active_track_mode = str(spec.get("track_mode") or self._track_mode or "av")
        subtitle_mode = (self._sub_combo.currentData() or "none") if active_track_mode == "av" else "none"
        subtitle_langs = self._resolve_selected_subtitle_langs() if subtitle_mode != "none" else []
        split_chapters = bool(self._split_chapters_check.isChecked()) if (
            self._current_strategy != "memory_stream" and not self._batch_urls
        ) else False
        time_frame_tuple = parse_time_frame(
            self._time_start_input.text(),
            self._time_end_input.text(),
            float(self._parsed_meta.get("duration") or 0.0),
        ) if (self._current_strategy != "memory_stream" and not self._batch_urls) else None

        pref_updates: Dict[str, Any] = {
            "lastIngestTrackMode": active_track_mode,
            "lastIngestSaveMode": self._save_mode,
            "lastIngestSubtitleMode": str(subtitle_mode),
            "lastIngestSubtitleLangs": subtitle_langs,
            "lastIngestSplitChapters": split_chapters,
        }
        if local_dir:
            pref_updates["lastLocalIngestPath"] = local_dir
        SettingsManager().set_many(pref_updates)

        format_id = str(spec.get("format_id") or "bestvideo+bestaudio/best")
        vcodec = str(spec.get("vcodec") or ("none" if active_track_mode == "audio" else "avc1"))
        acodec = str(spec.get("acodec") or ("none" if active_track_mode == "video" else "mp4a"))
        track_est_bytes = int(spec.get("estimated_bytes") or 0)
        fallback_est_bytes = int(self._parsed_meta.get("estimated_bytes") or self._parsed_meta.get("content_length") or 0)
        est_bytes = track_est_bytes if track_est_bytes > 0 else fallback_est_bytes

        checked_entries: List[Dict[str, Any]] = []
        for idx in range(self._items_list.count()):
            it = self._items_list.item(idx)
            if (it.flags() & Qt.ItemFlag.ItemIsUserCheckable or it.checkState() == Qt.CheckState.Checked) and (
                it.checkState() == Qt.CheckState.Checked
            ):
                u = str(it.data(Qt.ItemDataRole.UserRole) or "")
                extra = it.data(Qt.ItemDataRole.UserRole + 2)
                if u:
                    item_info = dict(extra) if isinstance(extra, dict) else {}
                    item_info.setdefault("url", u)
                    checked_entries.append(item_info)

        if self._batch_urls or len(checked_entries) > 1:
            targets = checked_entries or list(self._batch_entries) or [{"url": u} for u in self._batch_urls]
            for entry in targets:
                u = str(entry.get("url") or "")
                if not u:
                    continue
                item_folder_spec = str(entry.get("folder") or "").strip()
                item_filename = _sanitize_filename_input(str(entry.get("filename") or "")) or str(entry.get("title") or "").strip()
                item_local_dir = (item_folder_spec if (self._save_mode == "local" and item_folder_spec) else local_dir)
                item_folder_id = (
                    (self._resolve_folder_id_by_name(item_folder_spec) or folder_id)
                    if (self._save_mode == "cloud" and item_folder_spec)
                    else folder_id
                )
                req_payload: Dict[str, Any] = {
                    "url": u,
                    "save_mode": self._save_mode,
                    "target_folder_id": item_folder_id,
                    "local_dir": item_local_dir,
                    "format_id": format_id,
                    "vcodec": vcodec,
                    "acodec": acodec,
                    "track_mode": active_track_mode,
                    "subtitle_mode": str(subtitle_mode),
                    "allow_duplicate": True,
                }
                if subtitle_langs:
                    req_payload["subtitle_langs"] = subtitle_langs
                if item_filename:
                    req_payload["title"] = item_filename
                if entry.get("playlist_position"):
                    req_payload["playlist_position"] = int(entry["playlist_position"])
                if entry.get("requires_playlist_items"):
                    req_payload["requires_playlist_items"] = True
                self.ingest_submitted.emit(req_payload)
            return

        if not self._current_url:
            return
        custom_title = _sanitize_filename_input(self._filename_input.text()) if self._filename_input.isVisible() else ""
        resolved_title = custom_title or str(self._parsed_meta.get("title") or self._media_title_lbl.text())
        single_payload: Dict[str, Any] = {
            "url": self._current_url,
            "save_mode": self._save_mode,
            "target_folder_id": folder_id,
            "local_dir": local_dir,
            "strategy": self._parsed_meta.get("strategy") or self._current_strategy or None,
            "format_id": format_id,
            "vcodec": vcodec,
            "acodec": acodec,
            "track_mode": active_track_mode,
            "subtitle_mode": str(subtitle_mode),
            "title": resolved_title,
            "thumbnail_url": self._parsed_meta.get("thumbnail_url"),
            "estimated_bytes": est_bytes,
            "allow_duplicate": (self._allow_duplicate or not self._dup_banner.isVisible()) if self._save_mode == "cloud" else True,
        }
        if subtitle_langs:
            single_payload["subtitle_langs"] = subtitle_langs
        if time_frame_tuple is not None:
            single_payload["time_frame"] = time_frame_tuple
        if split_chapters:
            single_payload["split_chapters"] = True
        if len(checked_entries) == 1:
            if checked_entries[0].get("playlist_position"):
                single_payload["playlist_position"] = int(checked_entries[0]["playlist_position"])
            if checked_entries[0].get("requires_playlist_items"):
                single_payload["requires_playlist_items"] = True
        self.ingest_submitted.emit(single_payload)

    def apply_theme(self, theme: str) -> None:
        is_dark = str(theme or "light").lower() == "dark"
        self._theme = "dark" if is_dark else "light"
        if is_dark:
            bg, card_bg, subtle_bg = "#1C2029", "#232834", "#171B23"
            popup_bg = "#1F2430"
            border, border_strong = "rgba(210, 220, 238, 0.08)", "rgba(210, 220, 238, 0.14)"
            fg, sec_fg, sub_fg = "#C6CDD8", "#909AA8", "#6E7888"
            accent, accent_hover, hover_bg = "#4F86E8", "#6496EE", "#2B3140"
            sel_bg = "rgba(79, 134, 232, 0.18)"
        else:
            bg, card_bg, subtle_bg = "#FFFFFF", "#F7F9FC", "#F8FAFC"
            popup_bg = "#FFFFFF"
            border, border_strong = "rgba(15, 23, 42, 0.08)", "rgba(15, 23, 42, 0.14)"
            fg, sec_fg, sub_fg = "#0F172A", "#475569", "#64748B"
            accent, accent_hover, hover_bg = "#2563EB", "#1D4ED8", "#EEF2F7"
            sel_bg = "rgba(37, 99, 235, 0.10)"

        self._parse_page_btn.setIcon(get_svg_icon("reload", sub_fg, 13))
        self._close_btn.setIcon(get_svg_icon("close", sub_fg, 13))
        self._cloud_path_icon.setPixmap(get_svg_icon("folder", accent, 14).pixmap(QSize(14, 14)))
        for combo in (self._format_combo, self._sub_combo, self._sub_lang_combo):
            combo.set_chevron_color(sec_fg)
            combo.apply_popup_theme(popup_bg, border_strong, fg, hover_bg, sel_bg, accent)
        self._update_save_mode_ui()
        if self._active_folder_dialog is not None:
            self._active_folder_dialog.apply_theme(self._theme)

        self.setStyleSheet(
            f"""
            QFrame#downloadPanelWidget {{
                background-color: {bg};
                border-left: 1px solid {border};
                color: {fg};
                font-family: 'Segoe UI Variable', 'Inter', 'Noto Sans TC', 'Microsoft JhengHei UI', sans-serif;
            }}
            QWidget#dpBody {{ background-color: {bg}; }}
            QFrame#dpHeader {{ border-bottom: 1px solid {border}; background: {bg}; }}
            QFrame#dpFooter {{ border-top: 1px solid {border}; background: {bg}; }}
            QLabel#dpTitle, QLabel#dpCardTitle {{ font-weight: 600; font-size: 13px; color: {fg}; }}
            QLabel#dpFieldLabel {{ font-weight: 600; font-size: 12px; color: {sec_fg}; }}
            QLabel#dpCardSub {{ color: {sub_fg}; font-size: 11px; }}
            QLabel#dpStrategyBadge {{
                background: rgba(37, 99, 235, 0.12);
                color: {accent};
                padding: 2px 8px;
                border-radius: 999px;
                font-size: 11px;
                font-weight: 600;
            }}
            QFrame#dpCard {{
                background: {card_bg};
                border: 1px solid {border};
                border-radius: 10px;
            }}
            QLineEdit#dpInput {{
                background: {subtle_bg};
                color: {fg};
                border: 1px solid {border_strong};
                border-radius: 8px;
                padding: 0 10px;
                font-size: 12px;
            }}
            QLineEdit#dpInput:focus {{
                border-color: {accent};
                background: {bg};
            }}
            QFrame#dpSegBar {{
                background: {subtle_bg};
                border: 1px solid {border};
                border-radius: 9px;
            }}
            QPushButton#dpSegBtn {{
                border: none;
                border-radius: 7px;
                background: transparent;
                color: {sec_fg};
                font-size: 12px;
                font-weight: 500;
                padding: 0 8px;
            }}
            QPushButton#dpSegBtn:hover {{
                color: {fg};
                background: {hover_bg};
            }}
            QPushButton#dpSegBtn[active="true"] {{
                background: {card_bg};
                color: {accent};
                font-weight: 600;
                border: 1px solid {border_strong};
            }}
            QFrame#dpPathCard {{
                background: {subtle_bg};
                border: 1px solid {border_strong};
                border-radius: 8px;
            }}
            QFrame#dpPathCard:hover {{
                border-color: {accent};
            }}
            QLabel#dpPathText {{
                color: {fg};
                font-size: 12px;
            }}
            QComboBox {{
                background: {subtle_bg};
                color: {fg};
                border: 1px solid {border_strong};
                border-radius: 8px;
                padding: 0 28px 0 10px;
                font-size: 12px;
            }}
            QComboBox:hover {{
                border-color: {accent};
            }}
            QComboBox::drop-down {{
                border: none;
                width: 26px;
                background: transparent;
            }}
            QComboBox::down-arrow {{
                image: none;
                width: 0;
                height: 0;
            }}
            QListWidget#dpList {{
                background: {subtle_bg};
                color: {fg};
                border: 1px solid {border_strong};
                border-radius: 8px;
                padding: 4px;
                font-size: 12px;
                outline: none;
            }}
            QListWidget#dpList::item {{
                padding: 5px 8px;
                border-radius: 6px;
            }}
            QListWidget#dpList::item:hover {{
                background-color: {hover_bg};
            }}
            QListWidget#dpList::item:selected {{
                background-color: {sel_bg};
                color: {accent};
            }}
            QLabel#dpWarnBanner, QFrame#dpWarnFrame {{
                background: rgba(245, 158, 11, 0.12);
                border: 1px solid rgba(245, 158, 11, 0.35);
                border-radius: 8px;
                padding: 8px;
                color: #D97706;
            }}
            QFrame#dpToolBanner[state="info"] {{
                background: rgba(37, 99, 235, 0.10);
                border: 1px solid rgba(37, 99, 235, 0.28);
                border-radius: 8px;
                color: {accent};
            }}
            QFrame#dpToolBanner[state="error"] {{
                background: rgba(239, 68, 68, 0.12);
                border: 1px solid rgba(239, 68, 68, 0.35);
                border-radius: 8px;
                color: #DC2626;
            }}
            QPushButton#dpToolRetryBtn {{
                background: rgba(239, 68, 68, 0.15);
                color: #DC2626;
                border: 1px solid rgba(239, 68, 68, 0.35);
                border-radius: 6px;
                padding: 0 10px;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton#dpToolRetryBtn:hover {{
                background: rgba(239, 68, 68, 0.25);
            }}
            QPushButton#dpPrimaryBtn {{
                background: {accent};
                color: #FFFFFF;
                border: none;
                border-radius: 8px;
                padding: 8px 14px;
                font-weight: 600;
                font-size: 13px;
                width: 100%;
            }}
            QPushButton#dpPrimaryBtn:hover {{ background: {accent_hover}; }}
            QPushButton#dpSecBtn, QPushButton#dpCloseBtn {{
                background: transparent;
                color: {sec_fg};
                border: 1px solid {border_strong};
                border-radius: 8px;
                padding: 5px 12px;
                font-size: 12px;
            }}
            QPushButton#dpSecBtn:hover, QPushButton#dpCloseBtn:hover {{
                background: {hover_bg};
                color: {fg};
            }}
            QPushButton#dpCloseBtn {{ border: none; padding: 0; }}
            """
        )
