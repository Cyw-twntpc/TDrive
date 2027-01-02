"""Collapsible 340-440px right QSplitter ingest configuration panel for WebBrowserWorkspace."""

from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QListWidgetItem,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from core_app.application.ingest.process_utils import parse_time_frame
from core_app.core.errors import ErrorCode
from core_app.core.settings_manager import SettingsManager, get_localized_text
from core_app.presentation.native_ui.workspace.cloud_folder_picker_dialog import (
    CloudFolderPickerDialog,
    build_folder_path_str,
)
from core_app.presentation.native_ui.workspace.download_panel_formats import (
    _sanitize_filename_input,
    build_default_format_spec,
    format_display_url,
    format_mse_bytes,
    format_strategy_badge,
    infer_strategy,
    is_meaningful_title,
    rank_and_recommend_candidates,
    resolve_default_filename,
    track_option_labels,
)
from core_app.presentation.native_ui.workspace.download_panel_sections import (
    _CandidateRowWidget,
    _ClickablePathCard,
    build_destination_section,
    build_left_list_pane,
    build_panel_footer,
    build_panel_header,
    build_source_card,
    build_status_banners,
    build_track_format_section,
)
from core_app.presentation.native_ui.workspace.download_panel_theme import apply_download_panel_theme
from core_app.presentation.native_ui.workspace.format_catalog import (
    build_format_options,
    format_file_size,
)
from core_app.presentation.native_ui.workspace.icons import get_svg_icon
from core_app.presentation.native_ui.workspace.styled_tooltip import set_styled_tooltip


class DownloadPanelWidget(QDialog):
    """Standalone modeless two-column dialog for media sniffing, size preview, and ingest configuration."""

    ingest_submitted = Signal(dict)
    collapse_requested = Signal()
    folder_create_requested = Signal(str, int)
    tools_retry_requested = Signal()
    parse_page_requested = Signal()
    parse_url_requested = Signal(str, str)
    mse_capture_start_requested = Signal()
    mse_capture_save_requested = Signal(dict)
    mse_capture_cancel_requested = Signal()

    _format_display_url = staticmethod(format_display_url)
    _infer_strategy = staticmethod(infer_strategy)
    _format_strategy_badge = staticmethod(format_strategy_badge)
    _format_mse_bytes = staticmethod(format_mse_bytes)

    if TYPE_CHECKING:
        _browse_local_btn: Any
        _choose_cloud_btn: Any
        _cloud_dest_widget: Any
        _cloud_path_card: Any
        _cloud_path_lbl: Any
        _dest_cloud_btn: Any
        _dest_label: Any
        _dest_local_btn: Any
        _drm_banner: Any
        _dup_banner: Any
        _dup_check: Any
        _dup_label: Any
        _empty_list_lbl: Any
        _filename_input: Any
        _filename_label: Any
        _footer_summary_lbl: Any
        _format_combo: Any
        _format_label: Any
        _header_count_badge: Any
        _header_title: Any
        _items_label: Any
        _items_list: Any
        _list_sort_hint_lbl: Any
        _list_stack: Any
        _local_dest_widget: Any
        _local_path_input: Any
        _media_title_lbl: Any
        _media_url_lbl: Any
        _mse_cancel_btn: Any
        _mse_stats_lbl: Any
        _mse_title_lbl: Any
        _mse_toggle_btn: Any
        _parse_page_btn: Any
        _size_preview_badge: Any
        _split_chapters_check: Any
        _strategy_badge: Any
        _sub_combo: Any
        _sub_label: Any
        _sub_lang_combo: Any
        _sub_lang_label: Any
        _submit_btn: Any
        _time_end_input: Any
        _time_label: Any
        _time_row_widget: Any
        _time_start_input: Any
        _tool_banner: Any
        _tool_banner_lbl: Any
        _tool_retry_btn: Any
        _track_audio_btn: Any
        _track_av_btn: Any
        _track_mode_bar: Any
        _track_mode_label: Any
        _track_video_btn: Any
        _window_frame: Any

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.Dialog | Qt.WindowType.FramelessWindowHint)
        self.setObjectName("downloadPanelWidget")
        self.setModal(False)
        self.setMinimumSize(760, 540)
        self.resize(840, 580)
        self._has_positioned = False
        self._theme = "light"
        self._current_url = ""
        self._current_strategy = ""
        self._current_estimated_bytes = 0
        self._current_size_estimated = False
        self._user_selected_candidate_url = ""
        self._page_title = ""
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
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._window_frame = QFrame(self)
        self._window_frame.setObjectName("dpWindowFrame")
        root = QVBoxLayout(self._window_frame)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(build_panel_header(self))

        content_row = QHBoxLayout()
        content_row.setContentsMargins(0, 0, 0, 0)
        content_row.setSpacing(0)
        content_row.addWidget(build_left_list_pane(self), 0)

        self._scroll = QScrollArea(self._window_frame)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.viewport().installEventFilter(self)

        self._body = QWidget()
        self._body.setObjectName("dpBody")
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(16, 14, 16, 14)
        self._body_layout.setSpacing(10)

        build_status_banners(self)
        build_source_card(self)
        build_track_format_section(self)
        build_destination_section(self)
        self._body_layout.addStretch(1)

        self._scroll.setWidget(self._body)
        content_row.addWidget(self._scroll, 1)
        root.addLayout(content_row, 1)
        root.addWidget(build_panel_footer(self))
        outer.addWidget(self._window_frame)

    def show_centered_on(self, host_widget: Optional[QWidget]) -> None:
        """Center the standalone dialog over host_widget on first open, then show and raise."""
        if not self._has_positioned and host_widget is not None:
            geom = host_widget.frameGeometry()
            x = geom.center().x() - self.width() // 2
            y = geom.center().y() - self.height() // 2
            self.move(max(0, x), max(0, y))
            self._has_positioned = True
        self.show()
        self.raise_()
        self.activateWindow()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.collapse_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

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
        scroll = getattr(self, "_scroll", None)
        if scroll is not None and watched is scroll.viewport() and event.type() == QEvent.Type.Resize:
            self._body.setMaximumWidth(max(120, scroll.viewport().width()))
            self._update_cloud_path_display()
        elif watched is self._cloud_path_card and event.type() == QEvent.Type.Resize:
            self._update_cloud_path_display()
        return super().eventFilter(watched, event)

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
        self._save_mode = "local" if str(mode or "").lower() == "local" else "cloud"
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
        for key, btn in (
            ("av", self._track_av_btn),
            ("audio", self._track_audio_btn),
            ("video", self._track_video_btn),
        ):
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
        chosen = QFileDialog.getExistingDirectory(self.window() or self, title, self._get_local_dir())
        if chosen:
            norm = str(Path(chosen))
            self._local_path_input.setText(norm)
            set_styled_tooltip(self._local_path_input, norm, placement="top")
            SettingsManager().set("lastLocalIngestPath", norm)

    def _get_local_dir(self) -> str:
        raw = str(self._local_path_input.text() or "").strip()
        return raw if raw else str(Path.home() / "Downloads")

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
        return track_option_labels()

    def _populate_format_combo(self) -> None:
        self._format_combo.clear()
        formats = self._parsed_meta.get("formats") or []
        duration = float(self._parsed_meta.get("duration") or 0.0)
        if self._current_strategy == "memory_stream":
            self._ensure_default_format_option("memory_stream")
            self._update_size_preview()
            return
        if formats:
            for opt in build_format_options(
                formats,
                track_mode=self._track_mode,
                labels=self._track_option_labels(),
                duration=duration,
            ):
                self._format_combo.addItem(opt["label"], opt)
        else:
            self._ensure_default_format_option(self._current_strategy or "ytdlp_mux")
        self._update_size_preview()

    def _ensure_default_format_option(self, strategy: str = "") -> None:
        if self._format_combo.count() > 0:
            return
        spec = build_default_format_spec(
            strategy,
            self._track_mode,
            estimated_bytes=self._current_estimated_bytes,
            is_estimated=self._current_size_estimated,
        )
        self._format_combo.addItem(str(spec["label"]), spec)

    def _update_size_preview(self) -> None:
        """Refresh the summary-card size badge and footer summary for the active selection."""
        if not hasattr(self, "_size_preview_badge") or not hasattr(self, "_footer_summary_lbl"):
            return
        if self._batch_urls or len(self._parsed_meta.get("entries") or []) > 1:
            total = self._items_list.count()
            checked = len(self._collect_checked_entries())
            self._size_preview_badge.hide()
            summary = (
                get_localized_text("browser.footer_batch_summary", "{selected} / {total} items selected")
                .replace("{selected}", str(checked))
                .replace("{total}", str(total))
            )
            self._footer_summary_lbl.setText(summary)
            return

        spec = self._selected_format_spec()
        est = max(0, int(spec.get("estimated_bytes") or 0))
        is_est = bool(spec.get("is_size_estimated", True))
        if est <= 0:
            est = max(
                0,
                int(
                    self._parsed_meta.get("estimated_size")
                    or self._parsed_meta.get("content_length")
                    or self._current_estimated_bytes
                    or 0
                ),
            )
            is_est = bool(self._current_size_estimated or self._parsed_meta.get("formats"))

        dur = float(self._parsed_meta.get("duration") or 0.0)
        if est > 0 and dur > 0 and self._current_strategy != "memory_stream":
            tf = parse_time_frame(self._time_start_input.text(), self._time_end_input.text(), dur)
            if tf is not None and tf[1] > tf[0]:
                ratio = max(0.01, min(1.0, (tf[1] - tf[0]) / dur))
                est = max(1, int(est * ratio))
                is_est = True

        if est > 0:
            sz_str = format_file_size(est, estimated=is_est)
            tmpl = (
                get_localized_text("browser.size_preview_label", "Est. Size: {size}")
                if is_est
                else get_localized_text("browser.size_exact_label", "File Size: {size}")
            )
            label = tmpl.replace("{size}", sz_str)
            self._size_preview_badge.setText(label)
            self._size_preview_badge.show()
            self._footer_summary_lbl.setText(label)
        else:
            self._size_preview_badge.hide()
            if self._current_url:
                self._footer_summary_lbl.setText(get_localized_text("browser.size_unknown", "Size unknown"))
            else:
                self._footer_summary_lbl.clear()

    def _selected_format_spec(self) -> Dict[str, Any]:
        data = self._format_combo.currentData()
        if isinstance(data, dict):
            return dict(data)
        mode = self._track_mode if self._current_strategy != "memory_stream" else "av"
        fallback_fid = str(
            data
            or (
                "bestaudio[ext=m4a]/bestaudio/best"
                if mode == "audio"
                else ("bestvideo/best" if mode == "video" else "bestvideo+bestaudio/best")
            )
        )
        return {
            "format_id": fallback_fid,
            "vcodec": "none" if mode == "audio" else "avc1",
            "acodec": "none" if mode == "video" else "mp4a",
            "track_mode": mode,
            "estimated_bytes": 0,
        }

    def _update_items_list_visibility(self) -> None:
        """Switch left-pane stack between empty hint and fixed-height list without resizing the dialog."""
        count = self._items_list.count()
        has_items = count > 0
        if hasattr(self, "_list_stack"):
            self._list_stack.setCurrentIndex(1 if has_items else 0)
        if hasattr(self, "_header_count_badge"):
            self._header_count_badge.setText(str(count))
            self._header_count_badge.setVisible(has_items)

    def reset_source(self) -> None:
        """Reset panel back to empty-source defaults when switching to a blank tab."""
        self._is_parsing = False
        self._parsed_meta = {}
        self._candidates = []
        self._batch_urls = []
        self._batch_entries = []
        self._current_url = ""
        self._current_estimated_bytes = 0
        self._current_size_estimated = False
        self._user_selected_candidate_url = ""
        self._page_title = ""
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
        self._list_sort_hint_lbl.setText(
            get_localized_text("browser.list_sorted_by_size_hint", "Auto-recommended by size")
        )
        self._empty_list_lbl.setText(
            get_localized_text(
                "browser.list_empty_hint",
                "No downloadable media detected yet. Browse or play a video to populate this list.",
            )
        )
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
        if self._candidates and not self._batch_urls and not (self._parsed_meta.get("entries") or []):
            self.show_sniffed_candidates(self._candidates)
        self._update_size_preview()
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

    def show_duplicate_warning(self, file_name: str) -> None:
        """Display the duplicate-item banner prompting the user before re-ingesting."""
        self._dup_file_name = str(file_name or "")
        self._dup_label.setText(
            get_localized_text("browser.duplicate_warning", "Already saved in cloud drive as '{name}'.").replace(
                "{name}", self._dup_file_name
            )
        )
        self._dup_check.setChecked(False)
        self._dup_banner.show()

    def clear_tool_status(self) -> None:
        self._tool_retry_btn.hide()
        self._tool_banner.hide()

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

    def set_page_title(self, title: str) -> None:
        """Store the active webpage title and update the default filename when not user-edited."""
        clean = str(title or "").strip()
        self._page_title = clean
        if (
            is_meaningful_title(clean)
            and not self._filename_user_edited
            and not self._batch_urls
            and not (self._parsed_meta.get("entries") or [])
            and self._filename_input.isVisible()
        ):
            parsed_title = str(self._parsed_meta.get("title") or "").strip()
            if not self._parsed_meta or not is_meaningful_title(parsed_title):
                self._set_default_filename(clean)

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
        if clean_url != self._current_url:
            self._filename_user_edited = False
        self._parsed_meta = dict(meta or {})
        self._batch_urls = []
        self._current_url = clean_url
        raw_meta_title = str(meta.get("title") or "").strip()
        preferred_filename_src = (
            self._page_title
            if (is_meaningful_title(self._page_title) and not is_meaningful_title(raw_meta_title))
            else raw_meta_title
        )
        title_str = str(preferred_filename_src or self._current_url or get_localized_text("browser.panel_empty_title", "Media"))
        self._media_title_lbl.setText(title_str)
        self._set_filename_visible(True)
        self._set_default_filename(resolve_default_filename(self._page_title, raw_meta_title) if not is_meaningful_title(raw_meta_title) else raw_meta_title)
        self._update_strategy_badge(self._infer_strategy(self._current_url, str(meta.get("strategy") or "")))
        self._set_display_url(self._current_url)

        dup = meta.get("duplicate")
        if isinstance(dup, dict) and dup.get("file_name"):
            self.show_duplicate_warning(str(dup["file_name"]))
        else:
            self._dup_file_name = ""
            self._dup_banner.hide()

        self._populate_format_combo()
        self._populate_subtitle_lang_combo(meta)

        self._items_list.clear()
        for entry in (meta.get("entries") or []):
            it = QListWidgetItem(str(entry.get("title") or entry.get("url") or "Item"))
            it.setCheckState(Qt.CheckState.Checked)
            it.setData(Qt.ItemDataRole.UserRole, entry.get("url") or "")
            it.setData(Qt.ItemDataRole.UserRole + 2, dict(entry))
            self._items_list.addItem(it)
        self._update_items_list_visibility()
        self._update_track_mode_ui()
        self._update_size_preview()

        if meta.get("default_folder_id") is not None:
            known = {int(f["id"]) for f in self._folders}
            if not known or int(meta["default_folder_id"]) in known:
                self._selected_folder_id = int(meta["default_folder_id"])
                self._update_cloud_path_display()

    def _format_candidate_size_label(self, cand: Dict[str, Any]) -> str:
        size = max(0, int(cand.get("size_bytes") or cand.get("estimated_bytes") or 0))
        if size > 0:
            return format_file_size(size, estimated=bool(cand.get("is_size_estimated")))
        if cand.get("size_probed"):
            return get_localized_text("browser.size_unknown", "Size unknown")
        return get_localized_text("browser.size_probing", "Checking size...")

    def show_sniffed_candidates(
        self, candidates: List[Dict[str, Any]], page_title: Optional[str] = None
    ) -> None:
        if page_title is not None:
            self._page_title = str(page_title or "").strip()
        ranked = rank_and_recommend_candidates(candidates)
        self._candidates = ranked
        if self._batch_urls or (self._parsed_meta.get("entries") or []):
            return
        self._batch_urls = []
        rec_text = get_localized_text("browser.badge_recommended", "Recommended")
        self._items_list.blockSignals(True)
        try:
            self._items_list.clear()
            selected_row = -1
            for idx, cand in enumerate(ranked):
                url = str(cand.get("url") or "")
                label = str(cand.get("label") or url)
                if cand.get("is_drm"):
                    label = f"[DRM] {label}"
                strat = self._infer_strategy(url, str(cand.get("strategy") or ""))
                it = QListWidgetItem(label)
                it.setForeground(Qt.GlobalColor.transparent)
                it.setSizeHint(QSize(0, 56))
                it.setData(Qt.ItemDataRole.UserRole, url)
                it.setData(Qt.ItemDataRole.UserRole + 1, strat)
                it.setData(Qt.ItemDataRole.UserRole + 3, dict(cand))
                self._items_list.addItem(it)
                row_widget = _CandidateRowWidget(
                    title=label,
                    strategy_text=self._format_strategy_badge(strat),
                    size_text=self._format_candidate_size_label(cand),
                    recommended=bool(cand.get("recommended")),
                    recommended_text=rec_text,
                    is_drm=bool(cand.get("is_drm")),
                    parent=self._items_list,
                )
                self._items_list.setItemWidget(it, row_widget)
                if url and url == self._user_selected_candidate_url:
                    selected_row = idx
            if selected_row >= 0:
                self._items_list.setCurrentRow(selected_row)
            elif self._items_list.count() > 0:
                self._items_list.setCurrentRow(0)
        finally:
            self._items_list.blockSignals(False)
        self._update_items_list_visibility()

        if not ranked:
            return
        if not self._is_parsing and not self._parsed_meta and not self._user_selected_candidate_url:
            first = ranked[0]
            first_url = str(first.get("url") or "")
            if first_url != self._current_url:
                self._filename_user_edited = False
            self._current_url = first_url
            self._current_estimated_bytes = max(0, int(first.get("size_bytes") or first.get("estimated_bytes") or 0))
            self._current_size_estimated = bool(first.get("is_size_estimated"))
            self._media_title_lbl.setText(
                str(first.get("label") or get_localized_text("browser.sniffed_media_default", "Sniffed Media"))
            )
            self._set_filename_visible(True)
            self._set_default_filename(resolve_default_filename(self._page_title, str(first.get("label") or "")))
            self._update_strategy_badge(self._infer_strategy(first_url, str(first.get("strategy") or "")))
            self._set_display_url(self._current_url)
            self._populate_format_combo()
        elif self._user_selected_candidate_url:
            matched = next((c for c in ranked if c.get("url") == self._user_selected_candidate_url), None)
            if matched is not None:
                self._current_estimated_bytes = max(
                    0, int(matched.get("size_bytes") or matched.get("estimated_bytes") or 0)
                )
                self._current_size_estimated = bool(matched.get("is_size_estimated"))
                self._update_size_preview()

    def _populate_subtitle_lang_combo(self, meta: Dict[str, Any]) -> None:
        self._sub_lang_combo.clear()
        entries = list(meta.get("subtitle_entries") or [])
        if not entries:
            entries = [{"lang": str(code), "is_auto": False} for code in (meta.get("subtitles") or [])]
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
            if code:
                self._sub_lang_combo.addItem(f"{code} [{auto_tag}]" if item.get("is_auto") else code, code)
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
            self._user_selected_candidate_url = url
            cand_meta = item.data(Qt.ItemDataRole.UserRole + 3)
            if isinstance(cand_meta, dict):
                self._current_estimated_bytes = max(
                    0, int(cand_meta.get("size_bytes") or cand_meta.get("estimated_bytes") or 0)
                )
                self._current_size_estimated = bool(cand_meta.get("is_size_estimated"))
            else:
                self._current_estimated_bytes = 0
                self._current_size_estimated = False
            strat = self._infer_strategy(url, str(item.data(Qt.ItemDataRole.UserRole + 1) or ""))
            self._current_url = url
            self._filename_user_edited = False
            self._set_display_url(url)
            self._media_title_lbl.setText(item.text())
            self._set_filename_visible(True)
            default_name = resolve_default_filename(self._page_title, item.text())
            self._set_default_filename(default_name, force=True)
            already_parsed = url == str(self._parsed_meta.get("url") or "")
            if not already_parsed:
                self._parsed_meta = {}
            self._update_strategy_badge(strat)
            self._populate_format_combo()
            if strat != "memory_stream" and not already_parsed:
                self.parse_url_requested.emit(url, default_name or item.text())

    def _collect_checked_entries(self) -> List[Dict[str, Any]]:
        checked_entries: List[Dict[str, Any]] = []
        for idx in range(self._items_list.count()):
            it = self._items_list.item(idx)
            if it.checkState() == Qt.CheckState.Checked:
                u = str(it.data(Qt.ItemDataRole.UserRole) or "")
                extra = it.data(Qt.ItemDataRole.UserRole + 2)
                if u:
                    item_info = dict(extra) if isinstance(extra, dict) else {}
                    item_info.setdefault("url", u)
                    checked_entries.append(item_info)
        return checked_entries

    def _on_submit(self) -> None:
        folder_id = self._selected_folder_id if self._save_mode == "cloud" else None
        local_dir = self._get_local_dir() if self._save_mode == "local" else None
        spec = self._selected_format_spec()
        active_track_mode = str(spec.get("track_mode") or self._track_mode or "av")
        subtitle_mode = (self._sub_combo.currentData() or "none") if active_track_mode == "av" else "none"
        subtitle_langs = self._resolve_selected_subtitle_langs() if subtitle_mode != "none" else []
        allow_clip_opts = self._current_strategy != "memory_stream" and not self._batch_urls
        split_chapters = bool(self._split_chapters_check.isChecked()) if allow_clip_opts else False
        time_frame_tuple = (
            parse_time_frame(
                self._time_start_input.text(),
                self._time_end_input.text(),
                float(self._parsed_meta.get("duration") or 0.0),
            )
            if allow_clip_opts
            else None
        )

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
        checked_entries = self._collect_checked_entries()

        if self._batch_urls or len(checked_entries) > 1:
            targets = checked_entries or list(self._batch_entries) or [{"url": u} for u in self._batch_urls]
            for entry in targets:
                u = str(entry.get("url") or "")
                if not u:
                    continue
                item_folder_spec = str(entry.get("folder") or "").strip()
                item_filename = _sanitize_filename_input(str(entry.get("filename") or "")) or str(entry.get("title") or "").strip()
                item_local_dir = item_folder_spec if (self._save_mode == "local" and item_folder_spec) else local_dir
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
        apply_download_panel_theme(self, theme)


__all__ = [
    "DownloadPanelWidget",
    "_ClickablePathCard",
    "_sanitize_filename_input",
]
