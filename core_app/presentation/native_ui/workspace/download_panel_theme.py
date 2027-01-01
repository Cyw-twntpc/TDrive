"""Theme stylesheet and icon tokens helper for the standalone DownloadPanelWidget dialog."""

from PySide6.QtCore import QSize

from core_app.presentation.native_ui.workspace.icons import get_svg_icon


def apply_download_panel_theme(panel, theme: str) -> None:
    """Apply Cool Porcelain / Matte Charcoal QSS tokens and icon tints to DownloadPanelWidget."""
    is_dark = str(theme or "light").lower() == "dark"
    panel._theme = "dark" if is_dark else "light"
    if is_dark:
        bg, card_bg, subtle_bg = "#1C2029", "#232834", "#171B23"
        left_bg = "#181C24"
        popup_bg = "#1F2430"
        border, border_strong = "rgba(210, 220, 238, 0.08)", "rgba(210, 220, 238, 0.14)"
        fg, sec_fg, sub_fg = "#C6CDD8", "#909AA8", "#6E7888"
        accent, accent_hover, hover_bg = "#4F86E8", "#6496EE", "#2B3140"
        sel_bg = "rgba(79, 134, 232, 0.18)"
        rec_bg, rec_fg = "rgba(79, 134, 232, 0.22)", "#7FB0FF"
        size_bg, size_fg = "rgba(16, 185, 129, 0.18)", "#6EE7B7"
    else:
        bg, card_bg, subtle_bg = "#FFFFFF", "#F7F9FC", "#F8FAFC"
        left_bg = "#F8FAFC"
        popup_bg = "#FFFFFF"
        border, border_strong = "rgba(15, 23, 42, 0.08)", "rgba(15, 23, 42, 0.14)"
        fg, sec_fg, sub_fg = "#0F172A", "#475569", "#64748B"
        accent, accent_hover, hover_bg = "#2563EB", "#1D4ED8", "#EEF2F7"
        sel_bg = "rgba(37, 99, 235, 0.10)"
        rec_bg, rec_fg = "rgba(37, 99, 235, 0.12)", "#1D4ED8"
        size_bg, size_fg = "rgba(16, 185, 129, 0.12)", "#047857"

    panel._parse_page_btn.setIcon(get_svg_icon("reload", sub_fg, 13))
    panel._close_btn.setIcon(get_svg_icon("close", sub_fg, 13))
    panel._cloud_path_icon.setPixmap(get_svg_icon("folder", accent, 14).pixmap(QSize(14, 14)))
    for combo in (panel._format_combo, panel._sub_combo, panel._sub_lang_combo):
        combo.set_chevron_color(sec_fg)
        combo.apply_popup_theme(popup_bg, border_strong, fg, hover_bg, sel_bg, accent)
    panel._update_save_mode_ui()
    if panel._active_folder_dialog is not None:
        panel._active_folder_dialog.apply_theme(panel._theme)

    panel.setStyleSheet(
        f"""
        QDialog#downloadPanelWidget {{
            background-color: {bg};
            color: {fg};
            font-family: 'Segoe UI Variable', 'Inter', 'Noto Sans TC', 'Microsoft JhengHei UI', sans-serif;
        }}
        QFrame#dpWindowFrame {{
            background-color: {bg};
            border: 1px solid {border_strong};
            border-radius: 12px;
        }}
        QFrame#dpLeftPane {{
            background-color: {left_bg};
            border-right: 1px solid {border};
        }}
        QWidget#dpBody {{ background-color: {bg}; }}
        QFrame#dpHeader {{ border-bottom: 1px solid {border}; background: {bg}; }}
        QFrame#dpFooter {{ border-top: 1px solid {border}; background: {bg}; }}
        QLabel#dpTitle {{ font-weight: 600; font-size: 14px; color: {fg}; }}
        QLabel#dpCardTitle {{ font-weight: 600; font-size: 13px; color: {fg}; }}
        QLabel#dpFieldLabel {{ font-weight: 600; font-size: 12px; color: {sec_fg}; }}
        QLabel#dpCardSub, QLabel#dpFooterSummary {{ color: {sub_fg}; font-size: 11px; }}
        QLabel#dpCountBadge {{
            background: {rec_bg};
            color: {rec_fg};
            padding: 1px 7px;
            border-radius: 999px;
            font-size: 11px;
            font-weight: 600;
        }}
        QLabel#dpStrategyBadge {{
            background: {rec_bg};
            color: {rec_fg};
            padding: 2px 8px;
            border-radius: 999px;
            font-size: 11px;
            font-weight: 600;
        }}
        QLabel#dpSizeBadge {{
            background: {size_bg};
            color: {size_fg};
            padding: 2px 8px;
            border-radius: 999px;
            font-size: 11px;
            font-weight: 600;
        }}
        QLabel#dpRecommendBadge {{
            background: {rec_bg};
            color: {rec_fg};
            padding: 1px 6px;
            border-radius: 4px;
            font-size: 10px;
            font-weight: 700;
        }}
        QLabel#dpDrmRowBadge {{
            background: rgba(245, 158, 11, 0.16);
            color: #D97706;
            padding: 1px 6px;
            border-radius: 4px;
            font-size: 10px;
            font-weight: 700;
        }}
        QLabel#dpRowTitle {{
            font-size: 12px;
            font-weight: 600;
            color: {fg};
        }}
        QLabel#dpRowSub {{
            font-size: 11px;
            color: {sub_fg};
        }}
        QLabel#dpRowSize {{
            font-size: 11px;
            font-weight: 600;
            color: {size_fg};
        }}
        QFrame#dpEmptyListState {{
            background: {subtle_bg};
            border: 1px dashed {border_strong};
            border-radius: 10px;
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
            border-radius: 10px;
            padding: 4px;
            font-size: 12px;
            outline: none;
        }}
        QListWidget#dpList::item {{
            padding: 4px 6px;
            border-radius: 8px;
        }}
        QListWidget#dpList::item:hover {{
            background-color: {hover_bg};
        }}
        QListWidget#dpList::item:selected {{
            background-color: {sel_bg};
            color: {accent};
            border: 1px solid {accent};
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
            padding: 8px 18px;
            font-weight: 600;
            font-size: 13px;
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
