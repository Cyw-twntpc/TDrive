"""Theme stylesheet and icon tokens helper for WebBrowserWorkspace."""

from core_app.presentation.native_ui.workspace.icons import get_svg_icon
from core_app.presentation.native_ui.workspace.new_tab_widget import NewTabWidget
from core_app.presentation.native_ui.workspace.styled_tooltip import StyledTooltipManager


def apply_workspace_theme(workspace, theme: str) -> None:
    """Apply exact Cool Porcelain / Matte Charcoal shell, canvas, tab, and omnibox tokens."""
    is_dark = str(theme or "light").lower() == "dark"
    workspace._theme = "dark" if is_dark else "light"
    StyledTooltipManager.instance().set_theme(workspace._theme)
    workspace.nav_rail.apply_theme(workspace._theme)
    workspace.download_panel.apply_theme(workspace._theme)
    for rec in workspace._tabs:
        if isinstance(rec.get("widget"), NewTabWidget):
            rec["widget"].apply_theme(workspace._theme)

    if is_dark:
        shell_bg, canvas_bg, subtle_bg, hover_bg = "#15181F", "#1C2029", "#232834", "#2B3140"
        border, border_strong = "rgba(210, 220, 238, 0.08)", "rgba(210, 220, 238, 0.14)"
        fg, sec_fg = "#C6CDD8", "#909AA8"
        accent, accent_soft, accent_border = "#4F86E8", "rgba(79, 134, 232, 0.16)", "rgba(100, 150, 238, 0.34)"
    else:
        shell_bg, canvas_bg, subtle_bg, hover_bg = "#F3F5F9", "#FFFFFF", "#F7F9FC", "#EEF2F7"
        border, border_strong = "rgba(15, 23, 42, 0.08)", "rgba(15, 23, 42, 0.14)"
        fg, sec_fg = "#0F172A", "#475569"
        accent, accent_soft, accent_border = "#2563EB", "rgba(37, 99, 235, 0.10)", "rgba(37, 99, 235, 0.28)"

    workspace._new_tab_btn.setIcon(get_svg_icon("plus", sec_fg, 14))
    workspace._back_btn.setIcon(get_svg_icon("back", sec_fg, 15))
    workspace._fwd_btn.setIcon(get_svg_icon("forward", sec_fg, 15))
    workspace._reload_btn.setIcon(get_svg_icon("reload", sec_fg, 15))
    workspace._sniff_badge_btn.setIcon(get_svg_icon("download", accent, 14))
    workspace._clear_session_btn.setIcon(get_svg_icon("broom", sec_fg, 14))
    workspace._toggle_panel_btn.setIcon(get_svg_icon("panel", sec_fg, 14))
    for i, chip in enumerate(workspace._tab_chips):
        chip.apply_icons(is_dark, i == workspace._current_tab_index)

    workspace.setStyleSheet(
        f"""
        WebBrowserWorkspace {{
            background-color: {shell_bg};
            font-family: 'Segoe UI Variable', 'Inter', 'Noto Sans TC', 'Microsoft JhengHei UI', sans-serif;
        }}
        QFrame#browserCanvas {{
            background-color: {canvas_bg};
            border: 1px solid {border};
            border-radius: 16px;
        }}
        QFrame#browserTabRow {{
            background-color: {canvas_bg};
            border-top-left-radius: 16px;
            border-top-right-radius: 16px;
        }}
        QFrame#browserNavRow {{
            background-color: {canvas_bg};
            border-bottom: 1px solid {border};
        }}
        QFrame#browserTabChip {{
            background-color: transparent;
            border: 1px solid transparent;
            border-radius: 8px;
        }}
        QFrame#browserTabChip:hover {{
            background-color: {hover_bg};
        }}
        QFrame#browserTabChip[active="true"] {{
            background-color: {subtle_bg};
            border: 1px solid {border};
        }}
        QLabel#browserTabChipLabel {{
            color: {fg};
            font-size: 12px;
            font-weight: 500;
        }}
        QFrame#browserTabChip[active="true"] QLabel#browserTabChipLabel {{
            font-weight: 600;
        }}
        QPushButton#browserTabChipClose {{
            border: none;
            border-radius: 9px;
            background: transparent;
            padding: 0;
        }}
        QPushButton#browserTabChipClose:hover {{
            background-color: {border_strong};
        }}
        QLineEdit#browserOmnibox {{
            background-color: {subtle_bg};
            color: {fg};
            border: 1px solid {border};
            border-radius: 10px;
            padding: 4px 12px;
            font-size: 13px;
        }}
        QLineEdit#browserOmnibox:focus {{
            background-color: {canvas_bg};
            border: 1px solid {accent};
        }}
        QPushButton#browserIconBtn {{
            background: transparent;
            border: 1px solid transparent;
            border-radius: 8px;
            color: {sec_fg};
        }}
        QPushButton#browserIconBtn:hover {{
            background-color: {hover_bg};
        }}
        QPushButton#browserActionBtn {{
            background-color: {subtle_bg};
            color: {sec_fg};
            border: 1px solid {border};
            border-radius: 8px;
            padding: 0 11px;
            font-size: 12px;
            font-weight: 500;
        }}
        QPushButton#browserActionBtn:hover {{
            background-color: {hover_bg};
            color: {fg};
            border-color: {border_strong};
        }}
        QPushButton#browserSniffBadge {{
            background-color: {subtle_bg};
            color: {sec_fg};
            border: 1px solid {border};
            border-radius: 8px;
            padding: 0 11px;
            font-size: 12px;
            font-weight: 600;
        }}
        QPushButton#browserSniffBadge[hasMedia="true"] {{
            background-color: {accent_soft};
            color: {accent};
            border: 1px solid {accent_border};
        }}
        QPushButton#browserSniffBadge:hover {{
            background-color: {hover_bg};
        }}
        """
    )
