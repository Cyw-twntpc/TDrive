"""Modular UI section builders for the standalone two-column DownloadPanelWidget dialog."""

from PySide6.QtCore import QPoint, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from core_app.presentation.native_ui.workspace.format_catalog import _PanelComboBox


class _ClickablePathCard(QFrame):
    """Compact path display frame acting as a clickable trigger for CloudFolderPickerDialog."""

    clicked = Signal()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class _DraggableHeader(QFrame):
    """Frameless dialog header supporting smooth left-button drag movement."""

    def __init__(self, target_window: QWidget, parent=None):
        super().__init__(parent)
        self._target_window = target_window
        self._drag_offset: QPoint | None = None

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            child = self.childAt(event.position().toPoint())
            if not isinstance(child, QPushButton):
                self._drag_offset = event.globalPosition().toPoint() - self._target_window.frameGeometry().topLeft()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self._target_window.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class _CandidateRowWidget(QWidget):
    """Fixed-height (56px) two-line card rendered inside the left candidate QListWidget."""

    def __init__(
        self,
        title: str,
        strategy_text: str,
        size_text: str,
        recommended: bool = False,
        recommended_text: str = "Recommended",
        is_drm: bool = False,
        parent=None,
    ):
        super().__init__(parent)
        self.setFixedHeight(56)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 7, 10, 7)
        root.setSpacing(4)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(6)
        self._title_lbl = QLabel(str(title or ""), self)
        self._title_lbl.setObjectName("dpRowTitle")
        self._title_lbl.setMinimumWidth(0)
        self._title_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top_row.addWidget(self._title_lbl, 1)

        if recommended and not is_drm:
            badge = QLabel(recommended_text, self)
            badge.setObjectName("dpRecommendBadge")
            top_row.addWidget(badge, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        elif is_drm:
            drm_lbl = QLabel("DRM", self)
            drm_lbl.setObjectName("dpDrmRowBadge")
            top_row.addWidget(drm_lbl, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        bottom_row = QHBoxLayout()
        bottom_row.setContentsMargins(0, 0, 0, 0)
        bottom_row.setSpacing(6)
        self._sub_lbl = QLabel(str(strategy_text or ""), self)
        self._sub_lbl.setObjectName("dpRowSub")
        self._size_lbl = QLabel(str(size_text or ""), self)
        self._size_lbl.setObjectName("dpRowSize")
        bottom_row.addWidget(self._sub_lbl, 1)
        bottom_row.addWidget(self._size_lbl, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        root.addLayout(top_row)
        root.addLayout(bottom_row)


def build_panel_header(panel) -> QFrame:
    header = _DraggableHeader(panel, panel._window_frame)
    header.setObjectName("dpHeader")
    h_layout = QHBoxLayout(header)
    h_layout.setContentsMargins(16, 12, 12, 12)
    h_layout.setSpacing(8)
    panel._header_title = QLabel("", header)
    panel._header_title.setObjectName("dpTitle")
    panel._header_count_badge = QLabel("0", header)
    panel._header_count_badge.setObjectName("dpCountBadge")
    panel._header_count_badge.hide()
    panel._parse_page_btn = QPushButton("", header)
    panel._parse_page_btn.setObjectName("dpCloseBtn")
    panel._parse_page_btn.setFixedSize(28, 28)
    panel._parse_page_btn.setIconSize(QSize(13, 13))
    panel._parse_page_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    panel._parse_page_btn.clicked.connect(panel.parse_page_requested.emit)
    panel._close_btn = QPushButton("", header)
    panel._close_btn.setObjectName("dpCloseBtn")
    panel._close_btn.setFixedSize(28, 28)
    panel._close_btn.setIconSize(QSize(13, 13))
    panel._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    panel._close_btn.clicked.connect(panel.collapse_requested.emit)
    h_layout.addWidget(panel._header_title, 0)
    h_layout.addWidget(panel._header_count_badge, 0)
    h_layout.addStretch(1)
    h_layout.addWidget(panel._parse_page_btn, 0)
    h_layout.addWidget(panel._close_btn, 0)
    return header


def build_left_list_pane(panel) -> QFrame:
    pane = QFrame(panel._window_frame)
    pane.setObjectName("dpLeftPane")
    pane.setFixedWidth(296)
    layout = QVBoxLayout(pane)
    layout.setContentsMargins(12, 12, 12, 12)
    layout.setSpacing(8)

    top_meta = QVBoxLayout()
    top_meta.setContentsMargins(0, 0, 0, 0)
    top_meta.setSpacing(2)
    panel._items_label = QLabel("", pane)
    panel._items_label.setObjectName("dpFieldLabel")
    panel._list_sort_hint_lbl = QLabel("", pane)
    panel._list_sort_hint_lbl.setObjectName("dpCardSub")
    top_meta.addWidget(panel._items_label)
    top_meta.addWidget(panel._list_sort_hint_lbl)
    layout.addLayout(top_meta)

    panel._list_stack = QStackedWidget(pane)
    panel._list_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    empty_wrap = QFrame(panel._list_stack)
    empty_wrap.setObjectName("dpEmptyListState")
    empty_layout = QVBoxLayout(empty_wrap)
    empty_layout.setContentsMargins(16, 20, 16, 20)
    empty_layout.addStretch(1)
    panel._empty_list_lbl = QLabel("", empty_wrap)
    panel._empty_list_lbl.setObjectName("dpCardSub")
    panel._empty_list_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    panel._empty_list_lbl.setWordWrap(True)
    empty_layout.addWidget(panel._empty_list_lbl)
    empty_layout.addStretch(1)

    panel._items_list = QListWidget(panel._list_stack)
    panel._items_list.setObjectName("dpList")
    panel._items_list.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
    panel._items_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    panel._items_list.setVerticalScrollMode(QListWidget.ScrollMode.ScrollPerPixel)
    panel._items_list.setTextElideMode(Qt.TextElideMode.ElideRight)
    panel._items_list.setSpacing(3)
    panel._items_list.itemClicked.connect(panel._on_list_item_clicked)
    panel._items_list.itemChanged.connect(lambda _item: panel._update_size_preview())

    panel._list_stack.addWidget(empty_wrap)
    panel._list_stack.addWidget(panel._items_list)
    layout.addWidget(panel._list_stack, 1)

    panel._mse_card = QFrame(pane)
    panel._mse_card.setObjectName("dpCard")
    mse_layout = QVBoxLayout(panel._mse_card)
    mse_layout.setContentsMargins(10, 9, 10, 9)
    mse_layout.setSpacing(5)
    panel._mse_title_lbl = QLabel("", panel._mse_card)
    panel._mse_title_lbl.setObjectName("dpCardTitle")
    panel._mse_stats_lbl = QLabel("", panel._mse_card)
    panel._mse_stats_lbl.setObjectName("dpCardSub")
    panel._mse_stats_lbl.setWordWrap(True)
    panel._mse_stats_lbl.setMinimumWidth(0)
    panel._mse_stats_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    mse_btn_row = QHBoxLayout()
    mse_btn_row.setContentsMargins(0, 2, 0, 0)
    mse_btn_row.setSpacing(6)
    panel._mse_toggle_btn = QPushButton("", panel._mse_card)
    panel._mse_toggle_btn.setObjectName("dpSecBtn")
    panel._mse_toggle_btn.setFixedHeight(28)
    panel._mse_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    panel._mse_toggle_btn.clicked.connect(panel._on_mse_toggle_clicked)
    panel._mse_cancel_btn = QPushButton("", panel._mse_card)
    panel._mse_cancel_btn.setObjectName("dpSecBtn")
    panel._mse_cancel_btn.setFixedHeight(28)
    panel._mse_cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    panel._mse_cancel_btn.clicked.connect(panel.mse_capture_cancel_requested.emit)
    panel._mse_cancel_btn.hide()
    mse_btn_row.addWidget(panel._mse_toggle_btn, 1)
    mse_btn_row.addWidget(panel._mse_cancel_btn, 0)
    mse_layout.addWidget(panel._mse_title_lbl)
    mse_layout.addWidget(panel._mse_stats_lbl)
    mse_layout.addLayout(mse_btn_row)
    layout.addWidget(panel._mse_card, 0)

    panel._update_items_list_visibility()
    return pane


def build_status_banners(panel) -> None:
    body = panel._body
    layout = panel._body_layout

    panel._drm_banner = QLabel("", body)
    panel._drm_banner.setObjectName("dpWarnBanner")
    panel._drm_banner.setWordWrap(True)
    panel._drm_banner.setMinimumWidth(0)
    panel._drm_banner.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    panel._drm_banner.hide()
    layout.addWidget(panel._drm_banner)

    panel._tool_banner = QFrame(body)
    panel._tool_banner.setObjectName("dpToolBanner")
    panel._tool_banner.setProperty("state", "info")
    tb_layout = QHBoxLayout(panel._tool_banner)
    tb_layout.setContentsMargins(10, 8, 10, 8)
    tb_layout.setSpacing(8)
    panel._tool_banner_lbl = QLabel("", panel._tool_banner)
    panel._tool_banner_lbl.setWordWrap(True)
    panel._tool_banner_lbl.setMinimumWidth(0)
    panel._tool_banner_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    panel._tool_retry_btn = QPushButton("", panel._tool_banner)
    panel._tool_retry_btn.setObjectName("dpToolRetryBtn")
    panel._tool_retry_btn.setFixedHeight(26)
    panel._tool_retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    panel._tool_retry_btn.clicked.connect(panel.tools_retry_requested.emit)
    panel._tool_retry_btn.hide()
    tb_layout.addWidget(panel._tool_banner_lbl, 1)
    tb_layout.addWidget(panel._tool_retry_btn, 0)
    panel._tool_banner.hide()
    layout.addWidget(panel._tool_banner)

    panel._dup_banner = QFrame(body)
    panel._dup_banner.setObjectName("dpWarnFrame")
    dup_layout = QVBoxLayout(panel._dup_banner)
    dup_layout.setContentsMargins(10, 8, 10, 8)
    panel._dup_label = QLabel("", panel._dup_banner)
    panel._dup_label.setWordWrap(True)
    panel._dup_label.setMinimumWidth(0)
    panel._dup_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    panel._dup_check = QCheckBox("", panel._dup_banner)
    panel._dup_check.toggled.connect(lambda chk: setattr(panel, "_allow_duplicate", bool(chk)))
    dup_layout.addWidget(panel._dup_label)
    dup_layout.addWidget(panel._dup_check)
    panel._dup_banner.hide()
    layout.addWidget(panel._dup_banner)


def build_source_card(panel) -> None:
    body = panel._body
    layout = panel._body_layout

    summary_card = QFrame(body)
    summary_card.setObjectName("dpCard")
    sc_layout = QVBoxLayout(summary_card)
    sc_layout.setContentsMargins(12, 10, 12, 10)
    sc_layout.setSpacing(6)
    panel._media_title_lbl = QLabel("", summary_card)
    panel._media_title_lbl.setObjectName("dpCardTitle")
    panel._media_title_lbl.setWordWrap(True)
    panel._media_title_lbl.setMinimumWidth(0)
    panel._media_title_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    badges_row = QHBoxLayout()
    badges_row.setContentsMargins(0, 0, 0, 0)
    badges_row.setSpacing(6)
    panel._strategy_badge = QLabel("", summary_card)
    panel._strategy_badge.setObjectName("dpStrategyBadge")
    panel._strategy_badge.hide()
    panel._size_preview_badge = QLabel("", summary_card)
    panel._size_preview_badge.setObjectName("dpSizeBadge")
    panel._size_preview_badge.hide()
    badges_row.addWidget(panel._strategy_badge, 0)
    badges_row.addWidget(panel._size_preview_badge, 0)
    badges_row.addStretch(1)

    panel._media_url_lbl = QLabel("", summary_card)
    panel._media_url_lbl.setObjectName("dpCardSub")
    panel._media_url_lbl.setWordWrap(True)
    panel._media_url_lbl.setMinimumWidth(0)
    panel._media_url_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    sc_layout.addWidget(panel._media_title_lbl)
    sc_layout.addLayout(badges_row)
    sc_layout.addWidget(panel._media_url_lbl)
    layout.addWidget(summary_card)

    panel._filename_label = QLabel("", body)
    panel._filename_label.setObjectName("dpFieldLabel")
    panel._filename_input = QLineEdit(body)
    panel._filename_input.setObjectName("dpInput")
    panel._filename_input.setFixedHeight(34)
    panel._filename_input.setClearButtonEnabled(True)
    panel._filename_input.textEdited.connect(lambda _t: setattr(panel, "_filename_user_edited", True))
    layout.addWidget(panel._filename_label)
    layout.addWidget(panel._filename_input)


def build_track_format_section(panel) -> None:
    body = panel._body
    layout = panel._body_layout

    panel._track_mode_label = QLabel("", body)
    panel._track_mode_label.setObjectName("dpFieldLabel")
    layout.addWidget(panel._track_mode_label)

    track_bar = QFrame(body)
    track_bar.setObjectName("dpSegBar")
    panel._track_mode_bar = track_bar
    track_layout = QHBoxLayout(track_bar)
    track_layout.setContentsMargins(3, 3, 3, 3)
    track_layout.setSpacing(4)
    for attr, mode in (
        ("_track_av_btn", "av"),
        ("_track_audio_btn", "audio"),
        ("_track_video_btn", "video"),
    ):
        btn = QPushButton("", track_bar)
        btn.setObjectName("dpSegBtn")
        btn.setFixedHeight(30)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(lambda _chk=False, m=mode: panel._set_track_mode(m))
        setattr(panel, attr, btn)
        track_layout.addWidget(btn, 1)
    layout.addWidget(track_bar)

    panel._format_label = QLabel("", body)
    panel._format_label.setObjectName("dpFieldLabel")
    panel._format_combo = _PanelComboBox(body)
    panel._format_combo.currentIndexChanged.connect(lambda _idx: panel._update_size_preview())
    panel._sub_label = QLabel("", body)
    panel._sub_label.setObjectName("dpFieldLabel")
    panel._sub_combo = _PanelComboBox(body)
    panel._sub_combo.currentIndexChanged.connect(lambda _idx: panel._update_track_mode_ui())
    panel._sub_lang_label = QLabel("", body)
    panel._sub_lang_label.setObjectName("dpFieldLabel")
    panel._sub_lang_combo = _PanelComboBox(body)

    panel._time_label = QLabel("", body)
    panel._time_label.setObjectName("dpFieldLabel")
    panel._time_row_widget = QWidget(body)
    time_row = QHBoxLayout(panel._time_row_widget)
    time_row.setContentsMargins(0, 0, 0, 0)
    time_row.setSpacing(6)
    panel._time_start_input = QLineEdit(panel._time_row_widget)
    panel._time_start_input.setObjectName("dpInput")
    panel._time_start_input.setFixedHeight(32)
    panel._time_start_input.textChanged.connect(lambda _t: panel._update_size_preview())
    panel._time_sep_lbl = QLabel("-", panel._time_row_widget)
    panel._time_sep_lbl.setObjectName("dpFieldLabel")
    panel._time_end_input = QLineEdit(panel._time_row_widget)
    panel._time_end_input.setObjectName("dpInput")
    panel._time_end_input.setFixedHeight(32)
    panel._time_end_input.textChanged.connect(lambda _t: panel._update_size_preview())
    time_row.addWidget(panel._time_start_input, 1)
    time_row.addWidget(panel._time_sep_lbl, 0)
    time_row.addWidget(panel._time_end_input, 1)

    panel._split_chapters_check = QCheckBox("", body)

    for widget in (
        panel._format_label,
        panel._format_combo,
        panel._sub_label,
        panel._sub_combo,
        panel._sub_lang_label,
        panel._sub_lang_combo,
        panel._time_label,
        panel._time_row_widget,
        panel._split_chapters_check,
    ):
        layout.addWidget(widget)


def build_destination_section(panel) -> None:
    body = panel._body
    layout = panel._body_layout

    panel._dest_label = QLabel("", body)
    panel._dest_label.setObjectName("dpFieldLabel")
    layout.addWidget(panel._dest_label)

    seg_bar = QFrame(body)
    seg_bar.setObjectName("dpSegBar")
    seg_layout = QHBoxLayout(seg_bar)
    seg_layout.setContentsMargins(3, 3, 3, 3)
    seg_layout.setSpacing(4)
    for attr, mode in (("_dest_cloud_btn", "cloud"), ("_dest_local_btn", "local")):
        btn = QPushButton("", seg_bar)
        btn.setObjectName("dpSegBtn")
        btn.setFixedHeight(30)
        btn.setIconSize(QSize(13, 13))
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(lambda _chk=False, m=mode: panel._set_save_mode(m))
        setattr(panel, attr, btn)
        seg_layout.addWidget(btn, 1)
    layout.addWidget(seg_bar)

    panel._cloud_dest_widget = QWidget(body)
    cloud_row = QHBoxLayout(panel._cloud_dest_widget)
    cloud_row.setContentsMargins(0, 0, 0, 0)
    cloud_row.setSpacing(8)
    panel._cloud_path_card = _ClickablePathCard(panel._cloud_dest_widget)
    panel._cloud_path_card.setObjectName("dpPathCard")
    panel._cloud_path_card.setFixedHeight(34)
    panel._cloud_path_card.setCursor(Qt.CursorShape.PointingHandCursor)
    panel._cloud_path_card.clicked.connect(panel._open_cloud_folder_picker)
    cp_layout = QHBoxLayout(panel._cloud_path_card)
    cp_layout.setContentsMargins(10, 0, 10, 0)
    cp_layout.setSpacing(7)
    panel._cloud_path_icon = QLabel(panel._cloud_path_card)
    panel._cloud_path_lbl = QLabel("TDrive", panel._cloud_path_card)
    panel._cloud_path_lbl.setObjectName("dpPathText")
    panel._cloud_path_lbl.setMinimumWidth(0)
    cp_layout.addWidget(panel._cloud_path_icon, 0)
    cp_layout.addWidget(panel._cloud_path_lbl, 1)

    panel._choose_cloud_btn = QPushButton("", panel._cloud_dest_widget)
    panel._choose_cloud_btn.setObjectName("dpSecBtn")
    panel._choose_cloud_btn.setFixedHeight(34)
    panel._choose_cloud_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    panel._choose_cloud_btn.clicked.connect(panel._open_cloud_folder_picker)
    cloud_row.addWidget(panel._cloud_path_card, 1)
    cloud_row.addWidget(panel._choose_cloud_btn, 0)
    layout.addWidget(panel._cloud_dest_widget)

    panel._local_dest_widget = QWidget(body)
    local_row = QHBoxLayout(panel._local_dest_widget)
    local_row.setContentsMargins(0, 0, 0, 0)
    local_row.setSpacing(8)
    panel._local_path_input = QLineEdit(panel._local_dest_widget)
    panel._local_path_input.setObjectName("dpInput")
    panel._local_path_input.setFixedHeight(34)
    panel._browse_local_btn = QPushButton("", panel._local_dest_widget)
    panel._browse_local_btn.setObjectName("dpSecBtn")
    panel._browse_local_btn.setFixedHeight(34)
    panel._browse_local_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    panel._browse_local_btn.clicked.connect(panel._on_browse_local_clicked)
    local_row.addWidget(panel._local_path_input, 1)
    local_row.addWidget(panel._browse_local_btn, 0)
    layout.addWidget(panel._local_dest_widget)
    panel._local_dest_widget.hide()


def build_panel_footer(panel) -> QFrame:
    footer = QFrame(panel._window_frame)
    footer.setObjectName("dpFooter")
    f_layout = QHBoxLayout(footer)
    f_layout.setContentsMargins(16, 12, 16, 14)
    f_layout.setSpacing(12)
    panel._footer_summary_lbl = QLabel("", footer)
    panel._footer_summary_lbl.setObjectName("dpFooterSummary")
    panel._footer_summary_lbl.setMinimumWidth(0)
    panel._submit_btn = QPushButton("", footer)
    panel._submit_btn.setObjectName("dpPrimaryBtn")
    panel._submit_btn.setFixedHeight(38)
    panel._submit_btn.setMinimumWidth(180)
    panel._submit_btn.setIconSize(QSize(14, 14))
    panel._submit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
    panel._submit_btn.clicked.connect(panel._on_submit)
    f_layout.addWidget(panel._footer_summary_lbl, 1)
    f_layout.addWidget(panel._submit_btn, 0)
    return footer
