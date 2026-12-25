"""Theme palette and stylesheet builders for the native VideoPlayerWidget."""

from PySide6.QtGui import QColor


def normalize_player_theme(theme: str | None) -> str:
    """Normalize a theme string to either 'light' or 'dark'."""
    return "light" if str(theme or "dark").strip().lower() == "light" else "dark"


def get_video_player_palette(theme: str | None) -> dict:
    """Return Cool Porcelain ('light') or Matte Charcoal ('dark') design tokens for video player widgets."""
    is_dark = normalize_player_theme(theme) == "dark"
    if is_dark:
        return {
            "name": "dark",
            "is_dark": True,
            "shell_bg": "#15181F",
            "canvas_bg": "#1C2029",
            "subtle_bg": "#232834",
            "hover_bg": "#2B3140",
            "menu_bg": "#1C2029",
            "menu_border": "rgba(210, 220, 238, 0.18)",
            "menu_selected_bg": "rgba(79, 134, 232, 0.30)",
            "menu_selected_fg": "#FFFFFF",
            "menu_sep": "rgba(210, 220, 238, 0.12)",
            "text_primary": "#E6ECF5",
            "text_secondary": "#C6CDD8",
            "text_muted": "#909AA8",
            "icon_color": "#DCE4F0",
            "accent": "#4F86E8",
            "accent_start": "#5B95F7",
            "accent_end": "#3F76DF",
            "accent_light": "#8BC2FF",
            "accent_hover_start": "#6EA3FA",
            "accent_hover_end": "#4D84EA",
            "accent_pressed": "#386BD0",
            "accent_soft": "rgba(91, 149, 247, 0.24)",
            "accent_border": "rgba(139, 194, 255, 0.45)",
            "surface_border": "rgba(210, 220, 238, 0.16)",
            "pill_bg": "rgba(255, 255, 255, 0.06)",
            "pill_border": "rgba(255, 255, 255, 0.10)",
            "close_bg": "rgba(255, 255, 255, 0.08)",
            "close_border": "rgba(255, 255, 255, 0.14)",
            "icon_hover_bg": "rgba(255, 255, 255, 0.11)",
            "icon_pressed_bg": "rgba(255, 255, 255, 0.17)",
            "divider_bg": "rgba(255, 255, 255, 0.12)",
            "tooltip_bg": "rgba(18, 22, 30, 242)",
            "tooltip_border": "rgba(226, 232, 240, 40)",
            "time_fg": "rgba(216, 224, 236, 0.88)",
            "title_fg": "rgba(240, 244, 250, 0.94)",
            "error_fg": "#FECACA",
            "error_bg": "rgba(190, 18, 60, 0.34)",
            "error_border": "rgba(251, 113, 133, 0.45)",
            # QColor painting stops
            "top_scrim_0": QColor(8, 10, 16, 215),
            "top_scrim_1": QColor(8, 10, 16, 118),
            "top_scrim_2": QColor(8, 10, 16, 0),
            "capsule_bg_0": QColor(34, 40, 54, 228),
            "capsule_bg_1": QColor(22, 26, 36, 236),
            "capsule_bg_2": QColor(15, 18, 26, 242),
            "capsule_rim_0": QColor(255, 255, 255, 44),
            "capsule_rim_1": QColor(255, 255, 255, 18),
            "capsule_rim_2": QColor(255, 255, 255, 10),
            "capsule_shadow_rgb": (0, 0, 0),
            "slider_track": QColor(255, 255, 255, 36),
            "slider_track_hover": QColor(255, 255, 255, 46),
            "slider_glow": QColor(92, 150, 248, 52),
            "slider_fill_0": QColor("#4A85EE"),
            "slider_fill_1": QColor("#8BC2FF"),
            "slider_halo": QColor(139, 194, 255, 72),
            "slider_thumb": QColor("#F8FAFC"),
            "slider_thumb_border": QColor(110, 168, 254, 110),
            "slider_thumb_border_hover": QColor(110, 168, 254, 190),
            "overlay_bg_0": QColor(30, 36, 48, 232),
            "overlay_bg_1": QColor(16, 19, 27, 240),
            "overlay_rim_0": QColor(255, 255, 255, 42),
            "overlay_rim_1": QColor(255, 255, 255, 14),
            "overlay_glyph": QColor(230, 236, 245),
            "spinner_track": QColor(255, 255, 255, 28),
            "spinner_head": QColor("#8BC2FF"),
            "spinner_mid": QColor("#4A85EE"),
            "spinner_tail": QColor(74, 133, 238, 0),
            "time_pill_bg": QColor(18, 22, 32, 238),
            "time_pill_border": QColor(255, 255, 255, 34),
            "time_pill_fg": "#C6CDD8",
            "loading_fg": "#DCE4F0",
            "handle_bg": QColor(24, 29, 40, 228),
            "handle_border": QColor(255, 255, 255, 42),
            "osd_bg": QColor(20, 25, 35, 232),
            "osd_border": QColor(255, 255, 255, 38),
            "osd_fg": "#E6ECF5",
        }
    return {
        "name": "light",
        "is_dark": False,
        "shell_bg": "#F3F5F9",
        "canvas_bg": "#FFFFFF",
        "subtle_bg": "#F1F5F9",
        "hover_bg": "#E2E8F0",
        "menu_bg": "#FFFFFF",
        "menu_border": "rgba(15, 23, 42, 0.14)",
        "menu_selected_bg": "rgba(37, 99, 235, 0.14)",
        "menu_selected_fg": "#1D4ED8",
        "menu_sep": "rgba(15, 23, 42, 0.10)",
        "text_primary": "#0F172A",
        "text_secondary": "#334155",
        "text_muted": "#64748B",
        "icon_color": "#1E293B",
        "accent": "#2563EB",
        "accent_start": "#3B82F6",
        "accent_end": "#2563EB",
        "accent_light": "#60A5FA",
        "accent_hover_start": "#2563EB",
        "accent_hover_end": "#1D4ED8",
        "accent_pressed": "#1E40AF",
        "accent_soft": "rgba(37, 99, 235, 0.12)",
        "accent_border": "rgba(37, 99, 235, 0.36)",
        "surface_border": "rgba(15, 23, 42, 0.14)",
        "pill_bg": "rgba(15, 23, 42, 0.06)",
        "pill_border": "rgba(15, 23, 42, 0.12)",
        "close_bg": "rgba(255, 255, 255, 0.72)",
        "close_border": "rgba(15, 23, 42, 0.16)",
        "icon_hover_bg": "rgba(15, 23, 42, 0.09)",
        "icon_pressed_bg": "rgba(15, 23, 42, 0.15)",
        "divider_bg": "rgba(15, 23, 42, 0.14)",
        "tooltip_bg": "rgba(255, 255, 255, 246)",
        "tooltip_border": "rgba(15, 23, 42, 36)",
        "time_fg": "rgba(15, 23, 42, 0.86)",
        "title_fg": "rgba(15, 23, 42, 0.94)",
        "error_fg": "#9F1239",
        "error_bg": "rgba(255, 228, 230, 0.92)",
        "error_border": "rgba(225, 29, 72, 0.38)",
        # QColor painting stops
        "top_scrim_0": QColor(248, 250, 252, 232),
        "top_scrim_1": QColor(241, 245, 249, 152),
        "top_scrim_2": QColor(241, 245, 249, 0),
        "capsule_bg_0": QColor(255, 255, 255, 238),
        "capsule_bg_1": QColor(248, 250, 252, 240),
        "capsule_bg_2": QColor(241, 245, 249, 244),
        "capsule_rim_0": QColor(255, 255, 255, 230),
        "capsule_rim_1": QColor(15, 23, 42, 28),
        "capsule_rim_2": QColor(15, 23, 42, 42),
        "capsule_shadow_rgb": (15, 23, 42),
        "slider_track": QColor(15, 23, 42, 38),
        "slider_track_hover": QColor(15, 23, 42, 54),
        "slider_glow": QColor(37, 99, 235, 42),
        "slider_fill_0": QColor("#2563EB"),
        "slider_fill_1": QColor("#60A5FA"),
        "slider_halo": QColor(59, 130, 246, 66),
        "slider_thumb": QColor("#FFFFFF"),
        "slider_thumb_border": QColor(37, 99, 235, 135),
        "slider_thumb_border_hover": QColor(37, 99, 235, 220),
        "overlay_bg_0": QColor(255, 255, 255, 238),
        "overlay_bg_1": QColor(241, 245, 249, 244),
        "overlay_rim_0": QColor(255, 255, 255, 220),
        "overlay_rim_1": QColor(15, 23, 42, 38),
        "overlay_glyph": QColor(15, 23, 42),
        "spinner_track": QColor(15, 23, 42, 28),
        "spinner_head": QColor("#60A5FA"),
        "spinner_mid": QColor("#2563EB"),
        "spinner_tail": QColor(37, 99, 235, 0),
        "time_pill_bg": QColor(255, 255, 255, 244),
        "time_pill_border": QColor(15, 23, 42, 34),
        "time_pill_fg": "#0F172A",
        "loading_fg": "#0F172A",
        "handle_bg": QColor(250, 252, 255, 236),
        "handle_border": QColor(15, 23, 42, 42),
        "osd_bg": QColor(255, 255, 255, 240),
        "osd_border": QColor(15, 23, 42, 36),
        "osd_fg": "#0F172A",
    }


def build_player_root_stylesheet(theme: str | None) -> str:
    """Build stylesheet for VideoPlayerWidget root (video surface stays black) and themed tooltips."""
    pal = get_video_player_palette(theme)
    return f"""
        VideoPlayerWidget {{ background-color: #0B0E14; }}
        QToolTip {{
            color: {pal['text_primary']};
            background-color: {pal['tooltip_bg']};
            border: 1px solid {pal['tooltip_border']};
            padding: 5px 9px;
            border-radius: 6px;
            font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif;
        }}
    """


def build_player_menu_stylesheet(theme: str | None) -> str:
    """Build themed QMenu stylesheet for context, speed, audio, and subtitle menus."""
    pal = get_video_player_palette(theme)
    return f"""
        QMenu {{
            background-color: {pal['menu_bg']};
            color: {pal['text_primary']};
            border: 1px solid {pal['menu_border']};
            border-radius: 10px;
            padding: 5px;
            font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif;
            font-size: 12.5px;
        }}
        QMenu::item {{
            padding: 6px 18px 6px 12px;
            border-radius: 6px;
        }}
        QMenu::item:selected {{
            background-color: {pal['menu_selected_bg']};
            color: {pal['menu_selected_fg']};
        }}
        QMenu::item:disabled {{
            color: {pal['text_muted']};
        }}
        QMenu::separator {{
            height: 1px;
            background: {pal['menu_sep']};
            margin: 4px 8px;
        }}
    """


def build_player_button_styles(theme: str | None) -> dict[str, str]:
    """Build themed stylesheet fragments for VideoPlayerWidget controls."""
    pal = get_video_player_palette(theme)
    return {
        "title_label": (
            f"color: {pal['title_fg']}; font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif; "
            "font-weight: 600; font-size: 13.5px; letter-spacing: 0.2px; background: transparent; border: none;"
        ),
        "error_label": (
            f"color: {pal['error_fg']}; background: {pal['error_bg']}; "
            f"border: 1px solid {pal['error_border']}; border-radius: 9px; "
            "padding: 4px 12px; font-family: 'Segoe UI Variable', 'Segoe UI', sans-serif; "
            "font-size: 12px; font-weight: 600;"
        ),
        "close_button": f"""
            QPushButton {{
                background: {pal['close_bg']};
                border: 1px solid {pal['close_border']};
                border-radius: 17px;
                padding: 0;
            }}
            QPushButton:hover {{
                background: rgba(225, 29, 72, 0.86);
                border-color: rgba(251, 113, 133, 0.55);
            }}
        """,
        "play_button": f"""
            QPushButton {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {pal['accent_start']}, stop:1 {pal['accent_end']});
                border: 1px solid rgba(174, 210, 255, 0.35);
                border-radius: 18px;
                padding: 0;
            }}
            QPushButton:hover {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1, stop:0 {pal['accent_hover_start']}, stop:1 {pal['accent_hover_end']});
                border-color: rgba(210, 232, 255, 0.55);
            }}
            QPushButton:pressed {{
                background: {pal['accent_pressed']};
            }}
        """,
        "time_label": (
            f"color: {pal['time_fg']}; font-family: 'Segoe UI Variable', 'Consolas', monospace; "
            "font-size: 12px; font-weight: 500; padding-left: 6px; background: transparent; border: none;"
        ),
        "icon_btn": f"""
            QPushButton {{
                background: transparent;
                border: none;
                border-radius: 15px;
                padding: 0;
            }}
            QPushButton:hover {{
                background: {pal['icon_hover_bg']};
            }}
            QPushButton:pressed {{
                background: {pal['icon_pressed_bg']};
            }}
        """,
        "pill_btn": f"""
            QPushButton {{
                background: {pal['pill_bg']};
                color: {pal['text_primary']};
                font-family: 'Segoe UI Variable', 'Segoe UI', sans-serif;
                font-size: 11.5px;
                font-weight: 600;
                border: 1px solid {pal['pill_border']};
                border-radius: 13px;
                padding: 2px 10px;
            }}
            QPushButton:hover {{
                background: {pal['accent_soft']};
                border-color: {pal['accent_border']};
                color: {pal['menu_selected_fg']};
            }}
        """,
        "divider": f"background: {pal['divider_bg']}; border: none;",
        "collapse_handle_btn": f"""
            QPushButton {{
                background: transparent;
                color: {pal['text_primary']};
                border: none;
                font-family: 'Segoe UI Variable', 'Microsoft JhengHei UI', 'Segoe UI', sans-serif;
                font-size: 12px;
                font-weight: 600;
                padding: 4px 10px;
            }}
            QPushButton:hover {{
                color: {pal['accent']};
            }}
        """,
    }
