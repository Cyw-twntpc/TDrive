"""Win32 DWM frameless window constants, ctypes structures, and nativeEvent mixin."""

import ctypes
import logging
import sys
from typing import TYPE_CHECKING, Any

if sys.platform == "win32":
    import ctypes.wintypes as wt
else:
    wt: Any = None

from PySide6.QtWidgets import QApplication

logger = logging.getLogger(__name__)

# Win32 native frameless / DWM constants
_GWL_STYLE = -16
_WS_CAPTION = 0x00C00000
_WS_THICKFRAME = 0x00040000
_WS_SYSMENU = 0x00080000
_WS_MINIMIZEBOX = 0x00020000
_WS_MAXIMIZEBOX = 0x00010000

_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_FRAMECHANGED = 0x0020
_SWP_SHOWWINDOW = 0x0040
_HWND_TOPMOST = -1
_HWND_NOTOPMOST = -2

_WM_ERASEBKGND = 0x0014
_WM_NCCALCSIZE = 0x0083
_WM_NCHITTEST = 0x0084
_WM_NCACTIVATE = 0x0086

_HTCAPTION = 2
_HTLEFT = 10
_HTRIGHT = 11
_HTTOP = 12
_HTTOPLEFT = 13
_HTTOPRIGHT = 14
_HTBOTTOM = 15
_HTBOTTOMLEFT = 16
_HTBOTTOMRIGHT = 17

_SM_CXSIZEFRAME = 32
_SM_CYSIZEFRAME = 33
_SM_CXPADDEDBORDER = 92
_MONITOR_DEFAULTTONEAREST = 2

_DWMWA_USE_IMMERSIVE_DARK_MODE = 20
_DWMWA_WINDOW_CORNER_PREFERENCE = 33
_DWMWA_BORDER_COLOR = 34
_DWMWCP_ROUND = 2

if sys.platform == "win32":
    _LONG_PTR = ctypes.c_ssize_t

    class _MARGINS(ctypes.Structure):
        _fields_ = [
            ("cxLeftWidth", ctypes.c_int),
            ("cxRightWidth", ctypes.c_int),
            ("cyTopHeight", ctypes.c_int),
            ("cyBottomHeight", ctypes.c_int),
        ]

    class _NCCALCSIZE_PARAMS(ctypes.Structure):
        _fields_ = [
            ("rgrc", wt.RECT * 3),
            ("lppos", ctypes.c_void_p),
        ]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("rcMonitor", wt.RECT),
            ("rcWork", wt.RECT),
            ("dwFlags", wt.DWORD),
        ]

    _user32 = ctypes.windll.user32
    _dwmapi = ctypes.windll.dwmapi

    _user32.IsWindow.argtypes = [wt.HWND]
    _user32.IsWindow.restype = wt.BOOL
    _user32.IsIconic.argtypes = [wt.HWND]
    _user32.IsIconic.restype = wt.BOOL
    _user32.IsZoomed.argtypes = [wt.HWND]
    _user32.IsZoomed.restype = wt.BOOL
    _user32.GetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = _LONG_PTR
    _user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, _LONG_PTR]
    _user32.SetWindowLongPtrW.restype = _LONG_PTR
    _user32.SetWindowPos.argtypes = [
        wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT
    ]
    _user32.SetWindowPos.restype = wt.BOOL
    _user32.SetForegroundWindow.argtypes = [wt.HWND]
    _user32.SetForegroundWindow.restype = wt.BOOL
    _user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _user32.GetWindowRect.restype = wt.BOOL
    _user32.ScreenToClient.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    _user32.ScreenToClient.restype = wt.BOOL
    _user32.GetDpiForWindow.argtypes = [wt.HWND]
    _user32.GetDpiForWindow.restype = wt.UINT
    _user32.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wt.UINT]
    _user32.GetSystemMetricsForDpi.restype = ctypes.c_int
    _user32.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
    _user32.MonitorFromWindow.restype = wt.HMONITOR
    _user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wt.BOOL

    _dwmapi.DwmExtendFrameIntoClientArea.argtypes = [wt.HWND, ctypes.POINTER(_MARGINS)]
    _dwmapi.DwmExtendFrameIntoClientArea.restype = ctypes.c_long
    _dwmapi.DwmSetWindowAttribute.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
    _dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

    _MSG_MESSAGE_OFFSET = wt.MSG.message.offset
    _HANDLED_WIN32_MSGS = frozenset((_WM_ERASEBKGND, _WM_NCCALCSIZE, _WM_NCHITTEST, _WM_NCACTIVATE))
else:
    _MARGINS: Any = None
    _MONITORINFO: Any = None
    _NCCALCSIZE_PARAMS: Any = None
    _user32: Any = None
    _dwmapi: Any = None
    _MSG_MESSAGE_OFFSET = 0
    _HANDLED_WIN32_MSGS: frozenset[int] = frozenset()


def _resolve_user32():
    """Prefer main_window._user32 when patched by unit tests."""
    mw_mod = sys.modules.get("core_app.presentation.native_ui.windows.main_window")
    if mw_mod is not None and hasattr(mw_mod, "_user32"):
        return mw_mod._user32
    return _user32


def _resolve_dwmapi():
    mw_mod = sys.modules.get("core_app.presentation.native_ui.windows.main_window")
    if mw_mod is not None and hasattr(mw_mod, "_dwmapi"):
        return mw_mod._dwmapi
    return _dwmapi


def _get_win32_frame_insets(hwnd: int) -> tuple[int, int, int]:
    """Return (dpi, frame_x, frame_y) border thickness metrics for a Windows HWND."""
    user32 = _resolve_user32()
    if user32 is None:
        return (96, 0, 0)
    dpi = int(user32.GetDpiForWindow(hwnd) or 96)
    padded = int(user32.GetSystemMetricsForDpi(_SM_CXPADDEDBORDER, dpi))
    frame_x = int(user32.GetSystemMetricsForDpi(_SM_CXSIZEFRAME, dpi)) + padded
    frame_y = int(user32.GetSystemMetricsForDpi(_SM_CYSIZEFRAME, dpi)) + padded
    return (dpi, frame_x, frame_y)


class Win32FramelessMixin:
    """Mixin implementing native Win32 DWM frameless chrome, Aero Snap, and hit testing."""

    if TYPE_CHECKING:
        _win32_frameless_applied: bool
        _root_layout: Any
        title_bar: Any

        def winId(self) -> Any: ...
        def devicePixelRatioF(self) -> float: ...

    def _setup_win32_frameless(self) -> None:
        """Enable native Win32 frame styles and DWM attributes without triggering D3D11 black flicker."""
        user32 = _resolve_user32()
        dwmapi = _resolve_dwmapi()
        if sys.platform != "win32" or self._win32_frameless_applied or user32 is None or dwmapi is None:
            return
        if QApplication.platformName() != "windows":
            return
        try:
            hwnd = int(self.winId())
            if not user32.IsWindow(hwnd):
                return
            style = int(user32.GetWindowLongPtrW(hwnd, _GWL_STYLE))
            native_flags = _WS_CAPTION | _WS_THICKFRAME | _WS_MINIMIZEBOX | _WS_MAXIMIZEBOX | _WS_SYSMENU
            user32.SetWindowLongPtrW(hwnd, _GWL_STYLE, style | native_flags)

            is_win11 = sys.getwindowsversion().build >= 22000
            if is_win11:
                corner_pref = ctypes.c_int(_DWMWCP_ROUND)
                dwmapi.DwmSetWindowAttribute(
                    hwnd,
                    _DWMWA_WINDOW_CORNER_PREFERENCE,
                    ctypes.byref(corner_pref),
                    ctypes.sizeof(corner_pref),
                )
            else:
                margins = _MARGINS(0, 0, 1, 0)
                dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(margins))

            user32.SetWindowPos(
                hwnd, None, 0, 0, 0, 0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_FRAMECHANGED,
            )
            self._win32_frameless_applied = True
            self._root_layout.setContentsMargins(0, 0, 0, 0)
        except Exception as exc:
            logger.warning("Failed to enable native Win32 DWM frameless mode; using Qt fallback: %s", exc)

    def _apply_dwm_theme(self, is_dark: bool) -> None:
        """Sync Windows DWM dark mode and Win11 border color attributes with active theme."""
        dwmapi = _resolve_dwmapi()
        if not self._win32_frameless_applied or dwmapi is None:
            return
        try:
            hwnd = int(self.winId())
            dark_val = ctypes.c_int(1 if is_dark else 0)
            dwmapi.DwmSetWindowAttribute(
                hwnd,
                _DWMWA_USE_IMMERSIVE_DARK_MODE,
                ctypes.byref(dark_val),
                ctypes.sizeof(dark_val),
            )
            if sys.platform == "win32" and sys.getwindowsversion().build >= 22000:
                border_color = ctypes.c_uint32(0x0040312B if is_dark else 0x00E1D5CB)
                dwmapi.DwmSetWindowAttribute(
                    hwnd,
                    _DWMWA_BORDER_COLOR,
                    ctypes.byref(border_color),
                    ctypes.sizeof(border_color),
                )
        except Exception as exc:
            logger.debug("Skipped DWM theme attribute sync: %s", exc)

    def _handle_win32_nccalcsize(self, hwnd: int, lparam: int) -> tuple[bool, int]:
        """Strip OS titlebar chrome while clipping maximized frame overhang inside work area."""
        params = _NCCALCSIZE_PARAMS.from_address(lparam)
        rect = params.rgrc[0]
        user32 = _resolve_user32()
        if user32 is not None and user32.IsZoomed(hwnd):
            _, frame_x, frame_y = _get_win32_frame_insets(hwnd)
            rect.left += frame_x
            rect.right -= frame_x
            rect.top += frame_y
            rect.bottom -= frame_y

            monitor = user32.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST)
            if monitor:
                info = _MONITORINFO()
                info.cbSize = ctypes.sizeof(_MONITORINFO)
                if user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                    if (
                        info.rcMonitor.top == info.rcWork.top
                        and info.rcMonitor.bottom == info.rcWork.bottom
                        and info.rcMonitor.left == info.rcWork.left
                        and info.rcMonitor.right == info.rcWork.right
                    ):
                        rect.bottom -= 1
        return (True, 0)

    def _handle_win32_nchittest(self, hwnd: int, lparam: int) -> tuple[bool, int] | None:
        """Delegate titlebar drag (HTCAPTION) and window edge resize hit testing directly to Windows."""
        user32 = _resolve_user32()
        if user32 is None:
            return None

        x = ctypes.c_short(lparam & 0xFFFF).value
        y = ctypes.c_short((lparam >> 16) & 0xFFFF).value

        win_rect = wt.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(win_rect)):
            return None

        dpi, _, _ = _get_win32_frame_insets(hwnd)
        if not user32.IsZoomed(hwnd):
            border = max(5, round(6 * dpi / 96))
            left = x < win_rect.left + border
            right = x >= win_rect.right - border
            top = y < win_rect.top + border
            bottom = y >= win_rect.bottom - border

            if top and left:
                return (True, _HTTOPLEFT)
            if top and right:
                return (True, _HTTOPRIGHT)
            if bottom and left:
                return (True, _HTBOTTOMLEFT)
            if bottom and right:
                return (True, _HTBOTTOMRIGHT)
            if left:
                return (True, _HTLEFT)
            if right:
                return (True, _HTRIGHT)
            if top:
                return (True, _HTTOP)
            if bottom:
                return (True, _HTBOTTOM)

        pt = wt.POINT(x, y)
        if not user32.ScreenToClient(hwnd, ctypes.byref(pt)):
            return None
        dpr = self.devicePixelRatioF() or (dpi / 96.0)
        rel_x = pt.x / dpr
        rel_y = pt.y / dpr

        if 0 <= rel_y < self.title_bar.height() and 0 <= rel_x < self.title_bar.min_btn.geometry().left():
            return (True, _HTCAPTION)
        return None

    def nativeEvent(self, eventType, message):
        """Intercept Windows non-client messages for flicker-free DWM dragging and snapping."""
        user32 = _resolve_user32()
        if self._win32_frameless_applied and eventType in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            msg_addr = int(message)
            msg_id = ctypes.c_uint.from_address(msg_addr + _MSG_MESSAGE_OFFSET).value
            if msg_id not in _HANDLED_WIN32_MSGS:
                return super().nativeEvent(eventType, message)  # type: ignore[misc]
            msg = wt.MSG.from_address(msg_addr)
            if msg_id == _WM_ERASEBKGND:
                return (True, 1)
            if msg_id == _WM_NCACTIVATE and user32 is not None and msg.hWnd is not None and not user32.IsIconic(int(msg.hWnd)):
                return (True, 1)
            if msg_id == _WM_NCCALCSIZE:
                if msg.wParam == 0:
                    return (True, 0)
                if msg.hWnd is not None and msg.lParam is not None:
                    return self._handle_win32_nccalcsize(int(msg.hWnd), int(msg.lParam))
            if msg_id == _WM_NCHITTEST and msg.hWnd is not None and msg.lParam is not None:
                hit = self._handle_win32_nchittest(int(msg.hWnd), int(msg.lParam))
                if hit is not None:
                    return hit
        return super().nativeEvent(eventType, message)  # type: ignore[misc]
