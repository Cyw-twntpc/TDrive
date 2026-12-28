"""Themed New Tab page with empty-default user bookmarks and Batch Multi-Line URL Paste Card."""

from typing import Dict, List, Optional
from urllib.parse import urlparse

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsOpacityEffect,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from core_app.application.ingest.url_router import IngestUrlRouter
from core_app.core.settings_manager import get_localized_text
from core_app.presentation.native_ui.workspace.icons import get_svg_icon
from core_app.presentation.native_ui.workspace.styled_tooltip import set_styled_tooltip


class NewTabWidget(QScrollArea):
    """Browser New Tab surface reusing the top omnibox with frontend-matched tokens and i18n."""

    bookmark_clicked = Signal(str)
    bookmarks_changed = Signal(list)
    batch_urls_submitted = Signal(list)
    batch_entries_submitted = Signal(list)

    def __init__(self, bookmarks: Optional[List[Dict[str, str]]] = None, parent=None):
        super().__init__(parent)
        self.setObjectName("newTabPage")
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self._bookmarks: List[Dict[str, str]] = list(bookmarks) if bookmarks else []
        self._theme = "light"
        self._enter_anim: Optional[QPropertyAnimation] = None
        self._enter_effect: Optional[QGraphicsOpacityEffect] = None
        self._build_ui()
        self.retranslate_ui()
        self._render_bookmarks()
        self.apply_theme(self._theme)

    def _build_ui(self) -> None:
        container = QWidget(self)
        container.setObjectName("newTabCanvas")
        root = QHBoxLayout(container)
        root.setContentsMargins(28, 28, 28, 32)
        root.setSpacing(0)

        col_host = QWidget(container)
        col_host.setMaximumWidth(880)
        self._col_host = col_host
        outer = QVBoxLayout(col_host)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(20)

        # Header block
        header_box = QVBoxLayout()
        header_box.setSpacing(4)
        self._title_lbl = QLabel("", col_host)
        self._title_lbl.setObjectName("newTabHeading")
        self._sub_lbl = QLabel("", col_host)
        self._sub_lbl.setObjectName("newTabSubheading")
        self._sub_lbl.setWordWrap(True)
        header_box.addWidget(self._title_lbl)
        header_box.addWidget(self._sub_lbl)
        outer.addLayout(header_box)

        # Bookmarks section (disabled built-in defaults; user-curated only)
        bm_header = QHBoxLayout()
        bm_header.setSpacing(8)
        self._bm_label = QLabel("", col_host)
        self._bm_label.setObjectName("newTabSectionLabel")
        self._add_bm_btn = QPushButton("", col_host)
        self._add_bm_btn.setObjectName("newTabGhostBtn")
        self._add_bm_btn.setIconSize(QSize(13, 13))
        self._add_bm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._add_bm_btn.clicked.connect(self._on_add_bookmark)
        bm_header.addWidget(self._bm_label)
        bm_header.addStretch(1)
        bm_header.addWidget(self._add_bm_btn)
        outer.addLayout(bm_header)

        self._bm_empty_card = QFrame(col_host)
        self._bm_empty_card.setObjectName("bookmarkEmptyCard")
        empty_layout = QHBoxLayout(self._bm_empty_card)
        empty_layout.setContentsMargins(16, 14, 16, 14)
        empty_layout.setSpacing(10)
        self._bm_empty_icon = QLabel(self._bm_empty_card)
        self._bm_empty_lbl = QLabel("", self._bm_empty_card)
        self._bm_empty_lbl.setObjectName("bookmarkEmptyLabel")
        self._bm_empty_lbl.setWordWrap(True)
        empty_layout.addWidget(self._bm_empty_icon, 0)
        empty_layout.addWidget(self._bm_empty_lbl, 1)
        outer.addWidget(self._bm_empty_card)

        self._bm_grid_container = QWidget(col_host)
        self._bm_grid = QGridLayout(self._bm_grid_container)
        self._bm_grid.setContentsMargins(0, 0, 0, 0)
        self._bm_grid.setSpacing(12)
        outer.addWidget(self._bm_grid_container)

        # Batch Multi-Line URL Paste Card
        batch_card = QFrame(col_host)
        batch_card.setObjectName("batchPasteCard")
        bc_layout = QVBoxLayout(batch_card)
        bc_layout.setContentsMargins(18, 16, 18, 16)
        bc_layout.setSpacing(12)

        bc_title_row = QHBoxLayout()
        bc_title_row.setSpacing(8)
        self._batch_icon = QLabel(batch_card)
        self._batch_title_lbl = QLabel("", batch_card)
        self._batch_title_lbl.setObjectName("newTabSectionLabel")
        bc_title_row.addWidget(self._batch_icon, 0)
        bc_title_row.addWidget(self._batch_title_lbl, 1)

        self._batch_input = QPlainTextEdit(batch_card)
        self._batch_input.setObjectName("batchUrlInput")
        self._batch_input.setFixedHeight(124)

        bc_footer = QHBoxLayout()
        bc_footer.addStretch(1)
        self._batch_submit_btn = QPushButton("", batch_card)
        self._batch_submit_btn.setObjectName("newTabPrimaryBtn")
        self._batch_submit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._batch_submit_btn.clicked.connect(self._on_submit_batch)
        bc_footer.addWidget(self._batch_submit_btn)

        bc_layout.addLayout(bc_title_row)
        bc_layout.addWidget(self._batch_input)
        bc_layout.addLayout(bc_footer)
        outer.addWidget(batch_card)
        outer.addStretch(1)

        root.addStretch(1)
        root.addWidget(col_host, 1)
        root.addStretch(1)
        self.setWidget(container)

    def _clear_enter_animation(self) -> None:
        anim = self._enter_anim
        self._enter_anim = None
        self._enter_effect = None
        if anim is not None:
            anim.stop()
            anim.deleteLater()
        col_host = getattr(self, "_col_host", None)
        if col_host is not None and col_host.graphicsEffect() is not None:
            # Qt owns and deletes the active QGraphicsEffect inside setGraphicsEffect(None)
            col_host.setGraphicsEffect(None)

    def play_enter_animation(self, duration_ms: int = 140) -> None:
        """Fade the inner pure-Qt New Tab column smoothly on workspace entry (never wraps QWebEngineView)."""
        col_host = getattr(self, "_col_host", None)
        if col_host is None:
            return
        self._clear_enter_animation()
        eff = QGraphicsOpacityEffect(col_host)
        eff.setOpacity(0.0)
        col_host.setGraphicsEffect(eff)
        anim = QPropertyAnimation(eff, b"opacity", self)
        anim.setDuration(max(16, int(duration_ms)))
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.finished.connect(self._clear_enter_animation)
        self._enter_effect = eff
        self._enter_anim = anim
        anim.start()

    def retranslate_ui(self) -> None:
        """Update all visible New Tab labels and placeholders from active locale."""
        self._title_lbl.setText(get_localized_text("browser.home_title", "Web Media Browser & Ingest"))
        self._sub_lbl.setText(
            get_localized_text(
                "browser.home_subtitle",
                "Use the smart omnibox above for websites, searches, or t.me/ links to browse and detect downloadable media.",
            )
        )
        self._bm_label.setText(get_localized_text("browser.bookmarks_title", "Bookmarks"))
        self._add_bm_btn.setText(get_localized_text("browser.btn_add_bookmark", "Add Bookmark"))
        self._bm_empty_lbl.setText(
            get_localized_text("browser.bookmarks_empty", 'No bookmarks yet. Click "Add Bookmark" to save your favorite sites.')
        )
        self._batch_title_lbl.setText(get_localized_text("browser.batch_title", "Batch Multi-Line URL Ingest"))
        self._batch_input.setPlaceholderText(
            get_localized_text(
                "browser.batch_placeholder",
                "Paste multiple http:// or https:// media URLs (one per line) to inspect and queue together...",
            )
        )
        self._batch_submit_btn.setText(get_localized_text("browser.btn_analyze_batch", "Analyze Batch URLs"))

    def set_bookmarks(self, bookmarks: Optional[List[Dict[str, str]]]) -> None:
        self._bookmarks = list(bookmarks) if bookmarks else []
        self._render_bookmarks()

    def get_bookmarks(self) -> List[Dict[str, str]]:
        return list(self._bookmarks)

    def _render_bookmarks(self) -> None:
        while self._bm_grid.count():
            item = self._bm_grid.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()

        has_bookmarks = len(self._bookmarks) > 0
        self._bm_empty_card.setVisible(not has_bookmarks)
        self._bm_grid_container.setVisible(has_bookmarks)
        if not has_bookmarks:
            return

        is_dark = self._theme == "dark"
        accent_fg = "#4F86E8" if is_dark else "#2563EB"
        muted_fg = "#6E7888" if is_dark else "#64748B"

        cols = 4
        for idx, bm in enumerate(self._bookmarks):
            tile = QFrame(self._bm_grid_container)
            tile.setObjectName("bookmarkTile")
            t_layout = QHBoxLayout(tile)
            t_layout.setContentsMargins(12, 10, 8, 10)
            t_layout.setSpacing(8)

            label = bm.get("title") or urlparse(bm.get("url", "")).netloc or "Site"
            open_btn = QPushButton(label, tile)
            open_btn.setObjectName("bookmarkOpenBtn")
            open_btn.setIcon(get_svg_icon("bookmark", accent_fg, 15))
            open_btn.setIconSize(QSize(15, 15))
            set_styled_tooltip(open_btn, bm.get("url") or "", placement="top")
            open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            open_btn.clicked.connect(lambda _c=False, u=bm["url"]: self.bookmark_clicked.emit(u))

            rm_btn = QPushButton("", tile)
            rm_btn.setObjectName("bookmarkRemoveBtn")
            rm_btn.setIcon(get_svg_icon("close", muted_fg, 12))
            rm_btn.setIconSize(QSize(12, 12))
            rm_btn.setFixedSize(22, 22)
            rm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            rm_btn.clicked.connect(lambda _c=False, i=idx: self._remove_bookmark(i))

            t_layout.addWidget(open_btn, 1)
            t_layout.addWidget(rm_btn, 0)
            self._bm_grid.addWidget(tile, idx // cols, idx % cols)

    def _on_add_bookmark(self) -> None:
        title_dlg = get_localized_text("browser.dialog_add_bookmark_title", "Add Bookmark")
        url_prompt = get_localized_text("browser.dialog_add_bookmark_url", "URL (https://...):")
        url, ok1 = QInputDialog.getText(self, title_dlg, url_prompt)
        if not ok1 or not url.strip():
            return
        coerced = IngestUrlRouter.coerce_url(url.strip())
        title_default = urlparse(coerced).netloc or coerced
        lbl_prompt = get_localized_text("browser.dialog_add_bookmark_label", "Name:")
        label, ok2 = QInputDialog.getText(self, title_dlg, lbl_prompt, text=title_default)
        if not ok2:
            return
        self._bookmarks.append({"title": (label or title_default).strip(), "url": coerced})
        self._render_bookmarks()
        self.bookmarks_changed.emit(self.get_bookmarks())

    def _remove_bookmark(self, idx: int) -> None:
        if 0 <= idx < len(self._bookmarks):
            self._bookmarks.pop(idx)
            self._render_bookmarks()
            self.bookmarks_changed.emit(self.get_bookmarks())

    def _on_submit_batch(self) -> None:
        entries = IngestUrlRouter.parse_batch_entries(self._batch_input.toPlainText())
        if entries:
            self.batch_urls_submitted.emit([e["url"] for e in entries])
            self.batch_entries_submitted.emit(entries)

    def submit_batch_text(self, text: str) -> List[str]:
        """Parse multi-line URLs (including `URL | folder | filename` syntax) and emit signals."""
        self._batch_input.setPlainText(text)
        entries = IngestUrlRouter.parse_batch_entries(text)
        urls = [e["url"] for e in entries]
        if urls:
            self.batch_urls_submitted.emit(urls)
            self.batch_entries_submitted.emit(entries)
        return urls

    def apply_theme(self, theme: str) -> None:
        """Apply TDrive Cool Porcelain / Matte Charcoal theme tokens."""
        is_dark = str(theme or "light").lower() == "dark"
        self._theme = "dark" if is_dark else "light"
        if is_dark:
            canvas_bg, card_bg, subtle_bg = "#1C2029", "#232834", "#171B23"
            border, border_strong = "rgba(210, 220, 238, 0.08)", "rgba(210, 220, 238, 0.14)"
            title_fg, sec_fg, sub_fg = "#C6CDD8", "#909AA8", "#6E7888"
            accent, accent_hover, hover_bg = "#4F86E8", "#6496EE", "#2B3140"
        else:
            canvas_bg, card_bg, subtle_bg = "#FFFFFF", "#F7F9FC", "#F8FAFC"
            border, border_strong = "rgba(15, 23, 42, 0.08)", "rgba(15, 23, 42, 0.14)"
            title_fg, sec_fg, sub_fg = "#0F172A", "#475569", "#64748B"
            accent, accent_hover, hover_bg = "#2563EB", "#1D4ED8", "#EEF2F7"

        self._add_bm_btn.setIcon(get_svg_icon("plus", accent, 13))
        self._bm_empty_icon.setPixmap(get_svg_icon("bookmark", sub_fg, 16).pixmap(QSize(16, 16)))
        self._batch_icon.setPixmap(get_svg_icon("link", accent, 16).pixmap(QSize(16, 16)))
        self._render_bookmarks()

        self.setStyleSheet(
            f"""
            QScrollArea#newTabPage, QWidget#newTabCanvas {{
                background-color: {canvas_bg};
                border: none;
                font-family: 'Segoe UI Variable', 'Inter', 'Noto Sans TC', 'Microsoft JhengHei UI', sans-serif;
            }}
            QLabel#newTabHeading {{
                font-size: 20px;
                font-weight: 700;
                color: {title_fg};
            }}
            QLabel#newTabSubheading {{
                font-size: 13px;
                color: {sec_fg};
            }}
            QLabel#newTabSectionLabel {{
                font-size: 13px;
                font-weight: 600;
                color: {title_fg};
            }}
            QFrame#bookmarkEmptyCard {{
                background-color: {card_bg};
                border: 1px dashed {border_strong};
                border-radius: 12px;
            }}
            QLabel#bookmarkEmptyLabel {{
                font-size: 12px;
                color: {sub_fg};
            }}
            QFrame#bookmarkTile {{
                background-color: {card_bg};
                border: 1px solid {border};
                border-radius: 10px;
            }}
            QFrame#bookmarkTile:hover {{
                background-color: {hover_bg};
                border-color: {border_strong};
            }}
            QFrame#batchPasteCard {{
                background-color: {card_bg};
                border: 1px solid {border};
                border-radius: 12px;
            }}
            QPushButton#bookmarkOpenBtn {{
                border: none;
                background: transparent;
                color: {title_fg};
                text-align: left;
                font-weight: 600;
                font-size: 13px;
                padding: 2px 4px;
            }}
            QPushButton#bookmarkRemoveBtn {{
                border: none;
                border-radius: 6px;
                background: transparent;
            }}
            QPushButton#bookmarkRemoveBtn:hover {{
                background: {hover_bg};
            }}
            QPushButton#newTabGhostBtn {{
                border: 1px solid {border};
                background-color: {card_bg};
                color: {accent};
                border-radius: 8px;
                padding: 5px 12px;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#newTabGhostBtn:hover {{
                background-color: {hover_bg};
                border-color: {border_strong};
            }}
            QPlainTextEdit#batchUrlInput {{
                background-color: {subtle_bg};
                color: {title_fg};
                border: 1px solid {border_strong};
                border-radius: 8px;
                padding: 10px 12px;
                font-size: 13px;
            }}
            QPlainTextEdit#batchUrlInput:focus {{
                border-color: {accent};
            }}
            QPushButton#newTabPrimaryBtn {{
                background-color: {accent};
                color: #FFFFFF;
                border: none;
                border-radius: 8px;
                padding: 8px 18px;
                font-size: 13px;
                font-weight: 600;
            }}
            QPushButton#newTabPrimaryBtn:hover {{
                background-color: {accent_hover};
            }}
            """
        )
