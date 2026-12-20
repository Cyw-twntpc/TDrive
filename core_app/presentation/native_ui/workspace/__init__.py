"""Native WebBrowserWorkspace package: isolated QWebEngine browsing, sniffing, and ingest dock."""

from core_app.presentation.native_ui.workspace.download_panel_widget import DownloadPanelWidget
from core_app.presentation.native_ui.workspace.isolated_profile import (
    BrowserSniffInterceptor,
    IsolatedBrowserContext,
)
from core_app.presentation.native_ui.workspace.new_tab_widget import NewTabWidget
from core_app.presentation.native_ui.workspace.web_browser_workspace import WebBrowserWorkspace
from core_app.presentation.native_ui.workspace.workspace_nav_rail import WorkspaceNavRail

__all__ = [
    "BrowserSniffInterceptor",
    "DownloadPanelWidget",
    "IsolatedBrowserContext",
    "NewTabWidget",
    "WebBrowserWorkspace",
    "WorkspaceNavRail",
]
