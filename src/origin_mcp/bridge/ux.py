"""Pure-stdlib Windows UX helpers for the Origin MCP Bridge single-toggle App.

Provides:
- File logging (``bridge.log``) prefixed with ``[pid=...]`` so Launch.ogs never triggers
  Origin's Script Window via ``print()``.
- Native Windows ``MessageBoxW`` confirmation/error dialogs.
- Origin-owned floating status pill (``"MCP ON"``): borderless, non-activating,
  non-topmost (floats over Origin only), DPI-scaled, left-drag movable,
  auto-following Origin move/resize/minimize, with right-click context menu
  showing the live project name, PID, port, and ``"停止当前窗口 Bridge"``.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import ntpath
import os
import sys
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from origin_mcp.bridge.wire import default_bridge_instances_dir, default_bridge_temp_dir

_IDC_ARROW = 32512

MB_OK = 0x00000000
MB_ICONERROR = 0x00000010
MB_ICONINFORMATION = 0x00000040
MB_SETFOREGROUND = 0x00010000

# Floating status pill visual constants (Win32 COLORREF = 0x00BBGGRR)
_PILL_WIDTH_DIP = 92
_PILL_HEIGHT_DIP = 24
_PILL_RIGHT_GAP_DIP = 156
_PILL_TOP_OFFSET_DIP = 4
_PILL_POLL_MS = 120
_PILL_TIMER_ID = 0x4F50  # 'OP'
_PILL_TEXT = "MCP ON"


def _rgb(r: int, g: int, b: int) -> int:
    """Convert RGB channel values into a Win32 ``COLORREF`` (``0x00BBGGRR``)."""
    return (r & 0xFF) | ((g & 0xFF) << 8) | ((b & 0xFF) << 16)


def _as_handle_int(value: Any) -> int:
    """Convert a Win32 handle (``int``, ``ctypes.c_void_p``, or ``None``) to an integer."""
    if isinstance(value, ctypes.c_void_p):
        return int(value.value or 0)
    return int(value or 0)


_PILL_BG_COLOR = _rgb(0xEC, 0xFD, 0xF5)  # #ECFDF5 soft mint
_PILL_BORDER_COLOR = _rgb(0x10, 0xB9, 0x81)  # #10B981 subtle emerald
_PILL_DOT_COLOR = _rgb(0x16, 0xA3, 0x4A)  # #16A34A bright emerald
_PILL_TEXT_COLOR = _rgb(0x06, 0x5F, 0x46)  # #065F46 deep emerald

# Module-level WNDPROC pin table keyed by pill HWND integer value.
# Prevents Python GC from collecting a live ctypes WNDPROC while Win32 owns the
# window; entries are removed ONLY inside WM_NCDESTROY.
# Preserved across importlib.reload() so live pills never lose GC pins.
_LIVE_PILL_WNDPROCS_LOCK: threading.Lock = (
    globals().get("_LIVE_PILL_WNDPROCS_LOCK") or threading.Lock()
)
_existing_pill_wndprocs = globals().get("_LIVE_PILL_WNDPROCS")
_LIVE_PILL_WNDPROCS: dict[int, tuple[Any, Any]] = (
    _existing_pill_wndprocs if isinstance(_existing_pill_wndprocs, dict) else {}
)


def _win32_callback_factory() -> Any:
    """Return ``ctypes.WINFUNCTYPE`` on Windows or ``ctypes.CFUNCTYPE`` for unit-test mocks."""
    return getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_int32),
        ("top", ctypes.c_int32),
        ("right", ctypes.c_int32),
        ("bottom", ctypes.c_int32),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
    ]


class _PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", ctypes.c_void_p),
        ("fErase", ctypes.c_int),
        ("rcPaint", _RECT),
        ("fRestore", ctypes.c_int),
        ("fIncUpdate", ctypes.c_int),
        ("rgbReserved", ctypes.c_ubyte * 32),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_uint32),
    ]


def default_bridge_log_path() -> Path:
    """Return the default ``bridge.log`` path under ``<temp>/origin-mcp``."""
    return default_bridge_temp_dir() / "origin-mcp" / "bridge.log"


def append_bridge_log(message: str, *, log_path: Path | None = None) -> None:
    """Append a UTF-8 ``[pid=...]`` log entry without touching Origin's Script Window."""
    target = log_path if log_path is not None else default_bridge_log_path()
    with contextlib.suppress(OSError):
        target.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with target.open("a", encoding="utf-8") as handle:
            handle.write(f"[{ts}] [pid={os.getpid()}] {message.rstrip()}\n")


def format_project_display_name(
    project_path: str = "",
    *,
    window_title: str = "",
    untitled_label: str = "(未保存项目)",
) -> str:
    """Derive a concise display name for an Origin project from its path or window title."""
    cleaned = project_path.strip().rstrip("\\/")
    if cleaned:
        base = ntpath.basename(cleaned)
        if base and base.lower() not in {"untitled", "untitled.opju", "untitled.opj"}:
            return base
    title = window_title.strip()
    if " - " in title:
        tail = title.split(" - ", 1)[1].strip()
        if tail:
            if tail.endswith(" *"):
                tail = tail[:-2].strip()
            candidate = ntpath.basename(tail.rstrip("\\/"))
            if candidate and candidate.lower() not in {"untitled", "untitled.opju", "untitled.opj"}:
                return candidate
    return untitled_label


def _truncate_menu_text(text: str, *, max_len: int = 44) -> str:
    if len(text) <= max_len:
        return text
    return f"{text[: max_len - 1]}…"


def _bind_ux_win32_api(user32: Any) -> None:
    """Bind x64-safe ``argtypes`` / ``restype`` for native Windows ``MessageBoxW``."""
    hwnd_t = ctypes.c_void_p
    user32.MessageBoxW.argtypes = [hwnd_t, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
    user32.MessageBoxW.restype = ctypes.c_int


def show_message_box(
    title: str,
    text: str,
    *,
    owner_hwnd: int | None = None,
    is_error: bool = False,
    user32: Any | None = None,
) -> bool:
    """Show a native Windows ``MessageBoxW`` dialog (no-op returning False off Windows)."""
    dll = user32
    if dll is None:
        if sys.platform != "win32":
            return False
        dll = ctypes.WinDLL("user32", use_last_error=True)
    _bind_ux_win32_api(dll)
    flags = MB_OK | MB_SETFOREGROUND | (MB_ICONERROR if is_error else MB_ICONINFORMATION)
    with contextlib.suppress(Exception):
        dll.MessageBoxW(
            ctypes.c_void_p(owner_hwnd) if owner_hwnd else None,
            text,
            title,
            flags,
        )
        return True
    return False


def _pill_anchor_point(
    main_rect: tuple[int, int, int, int],
    work_rect: tuple[int, int, int, int] | None,
) -> tuple[int, int]:
    """Return Origin's top-right anchor, compensating for maximized off-screen frame overhang."""
    left, top, right, _bottom = main_rect
    anchor_right = right
    anchor_top = top
    if work_rect is not None:
        w_left, w_top, w_right, _w_bottom = work_rect
        if left < w_left and right > w_right:
            anchor_right = w_right
        if top < w_top:
            anchor_top = w_top
    return anchor_right, anchor_top


def _clamp_to_bounds(
    x: int,
    y: int,
    *,
    pill_w: int,
    pill_h: int,
    work_rect: tuple[int, int, int, int] | None,
) -> tuple[int, int]:
    """Clamp pill top-left ``(x, y)`` cleanly inside visible work-area bounds."""
    if work_rect is None:
        return x, y
    w_left, w_top, w_right, w_bottom = work_rect
    max_x = max(w_left, w_right - pill_w)
    max_y = max(w_top, w_bottom - pill_h)
    return max(w_left, min(x, max_x)), max(w_top, min(y, max_y))


def compute_pill_position(
    main_rect: tuple[int, int, int, int],
    work_rect: tuple[int, int, int, int] | None,
    *,
    pill_w: int,
    pill_h: int,
    offset_x: int,
    offset_y: int,
    clamp_to_main: bool = False,
    main_margin_px: int = 8,
) -> tuple[int, int]:
    """Compute screen ``(x, y)`` for the pill anchored to Origin's top-right corner."""
    anchor_right, anchor_top = _pill_anchor_point(main_rect, work_rect)
    x = anchor_right + offset_x
    y = anchor_top + offset_y
    if clamp_to_main:
        m_left, m_top, m_right, m_bottom = main_rect
        min_x = m_left + main_margin_px
        max_x = max(min_x, m_right - pill_w - main_margin_px)
        min_y = max(m_top, work_rect[1]) if work_rect is not None else m_top
        max_y = max(min_y, m_bottom - pill_h)
        x = max(min_x, min(x, max_x))
        y = max(min_y, min(y, max_y))
    return _clamp_to_bounds(x, y, pill_w=pill_w, pill_h=pill_h, work_rect=work_rect)


class FloatingStatusPill:
    """Origin-owned borderless floating ``MCP ON`` pill using pure stdlib + Win32 ``ctypes``.

    Properties & safety guarantees:
    - ``WS_POPUP`` with ``WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE`` and ``hwndOwner = main_hwnd``
      (NO ``HWND_TOPMOST``): stays above Origin only, hidden from taskbar/Alt+Tab, never steals
      focus, hides when Origin minimizes, and dies automatically if Origin exits.
    - Explicit x64-safe ``argtypes`` / ``restype`` for every Win32/GDI/DWM function.
    - Unique per-instance window class name + ``UnregisterClassW`` on teardown so repeated
      ON/OFF toggles and ``importlib.reload()`` never collide on stale ``WNDPROC`` thunks.
    - Strong reference to ``WNDPROC`` on ``self`` AND module-level ``_LIVE_PILL_WNDPROCS``
      until ``WM_NCDESTROY``.
    - Thread-safe ``destroy()``: runs directly on Origin's UI thread or posts ``WM_APP_DESTROY``
      from background threads (e.g. remote ``origin_status(stop_bridge=True)``).
    """

    # Window & message constants
    CS_HREDRAW = 0x0002
    CS_VREDRAW = 0x0001
    WS_POPUP = 0x80000000
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_NOACTIVATE = 0x08000000
    SW_HIDE = 0
    SW_SHOWNOACTIVATE = 4
    SWP_NOSIZE = 0x0001
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    MA_NOACTIVATE = 3

    WM_NULL = 0x0000
    WM_DESTROY = 0x0002
    WM_PAINT = 0x000F
    WM_ERASEBKGND = 0x0014
    WM_ENDSESSION = 0x0016
    WM_MOUSEACTIVATE = 0x0021
    WM_NCDESTROY = 0x0082
    WM_TIMER = 0x0113
    WM_MOUSEMOVE = 0x0200
    WM_LBUTTONDOWN = 0x0201
    WM_LBUTTONUP = 0x0202
    WM_RBUTTONUP = 0x0205
    WM_CAPTURECHANGED = 0x0215
    WM_DPICHANGED = 0x02E0
    WM_APP_DESTROY = 0x8010

    # GDI / Menu / Monitor / DWM constants
    TRANSPARENT = 1
    PS_SOLID = 0
    FW_SEMIBOLD = 600
    DEFAULT_CHARSET = 1
    OUT_DEFAULT_PRECIS = 0
    CLIP_DEFAULT_PRECIS = 0
    CLEARTYPE_QUALITY = 5
    DEFAULT_PITCH = 0
    FF_SWISS = 0x20
    DT_LEFT = 0x0000
    DT_VCENTER = 0x0004
    DT_SINGLELINE = 0x0020
    DT_NOPREFIX = 0x0800

    MF_STRING = 0x0000
    MF_GRAYED = 0x0001
    MF_DISABLED = 0x0002
    MF_SEPARATOR = 0x0800
    TPM_LEFTALIGN = 0x0000
    TPM_TOPALIGN = 0x0000
    TPM_RIGHTBUTTON = 0x0002
    TPM_NONOTIFY = 0x0080
    TPM_RETURNCMD = 0x0100
    CMD_INFO_PROJECT = 1001
    CMD_INFO_CONN = 1002
    CMD_STOP = 1003
    CMD_INFO = CMD_INFO_PROJECT

    MONITOR_DEFAULTTONEAREST = 0x00000002
    SM_XVIRTUALSCREEN = 76
    SM_YVIRTUALSCREEN = 77
    SM_CXVIRTUALSCREEN = 78
    SM_CYVIRTUALSCREEN = 79

    DWMWA_WINDOW_CORNER_PREFERENCE = 33
    DWMWCP_ROUND = 2

    def __init__(
        self,
        *,
        main_hwnd: int,
        port: int,
        pid: int | None = None,
        on_stop: Callable[[], None] | None = None,
        on_owner_close: Callable[[], None] | None = None,
        get_status_info: Callable[[], dict[str, Any]] | None = None,
        instances_dir: Path | None = None,
        poll_ms: int = _PILL_POLL_MS,
        user32: Any | None = None,
        gdi32: Any | None = None,
        kernel32: Any | None = None,
        dwmapi: Any | None = None,
        require_win32: bool = True,
        log_path: Path | None = None,
    ) -> None:
        self._main_hwnd = int(main_hwnd)
        self._port = int(port)
        self._pid = int(pid) if pid is not None else os.getpid()
        self._on_stop = on_stop
        self._on_owner_close = on_owner_close
        self._get_status_info = get_status_info
        self._instances_dir = instances_dir
        self._poll_ms = max(30, int(poll_ms))
        self._injected_user32 = user32
        self._injected_gdi32 = gdi32
        self._injected_kernel32 = kernel32
        self._injected_dwmapi = dwmapi
        self._require_win32 = require_win32
        self._log_path = log_path

        self._user32: Any = None
        self._gdi32: Any = None
        self._kernel32: Any = None
        self._dwmapi: Any = None
        self._wndproc_type: Any = None
        self._wndclass_struct: Any = None
        self._wndproc_ref: Any = None

        self._lock = threading.Lock()
        self._destroy_done = threading.Event()
        self._explicit_destroy = False
        self._owner_close_notified = False
        self._ui_thread_id: int | None = None
        self._hinstance: int | None = None
        self._class_name: str | None = None
        self._hwnd: int | None = None
        self._timer_id: int | None = None

        # Layout / DPI / drag state
        self._dpi: int = 96
        self._scale: float = 1.0
        self._width: int = _PILL_WIDTH_DIP
        self._height: int = _PILL_HEIGHT_DIP
        self._offset_x: int = -(_PILL_RIGHT_GAP_DIP + _PILL_WIDTH_DIP)
        self._offset_y: int = _PILL_TOP_OFFSET_DIP
        self._user_moved: bool = False
        self._pos: tuple[int, int] = (0, 0)
        self._visible: bool = False
        self._dragging: bool = False
        self._drag_cursor_start: tuple[int, int] = (0, 0)
        self._drag_win_start: tuple[int, int] = (0, 0)

        # Owned GDI handles released on teardown
        self._bg_brush: int | None = None
        self._border_pen: int | None = None
        self._dot_brush: int | None = None
        self._dot_pen: int | None = None
        self._font: int | None = None

    @property
    def hwnd(self) -> int | None:
        with self._lock:
            return self._hwnd

    @property
    def class_name(self) -> str | None:
        with self._lock:
            return self._class_name

    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def position(self) -> tuple[int, int]:
        return self._pos

    @property
    def size(self) -> tuple[int, int]:
        return (self._width, self._height)

    @property
    def offset(self) -> tuple[int, int]:
        return (self._offset_x, self._offset_y)

    def _bind_win32_api(
        self,
        user32: Any,
        gdi32: Any,
        kernel32: Any,
        dwmapi: Any | None = None,
    ) -> None:
        """Declare strict x64-safe ``argtypes`` and ``restype`` before issuing any Win32 call."""
        cb_factory = _win32_callback_factory()
        lresult = ctypes.c_ssize_t
        wparam = ctypes.c_size_t
        lparam = ctypes.c_ssize_t
        hwnd_t = ctypes.c_void_p
        hdc_t = ctypes.c_void_p
        handle_t = ctypes.c_void_p
        uint_t = ctypes.c_uint
        dword_t = ctypes.c_uint32

        wndproc_type = cb_factory(lresult, hwnd_t, uint_t, wparam, lparam)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("style", ctypes.c_uint),
                ("lpfnWndProc", wndproc_type),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", handle_t),
                ("hIcon", handle_t),
                ("hCursor", handle_t),
                ("hbrBackground", handle_t),
                ("lpszMenuName", ctypes.c_wchar_p),
                ("lpszClassName", ctypes.c_wchar_p),
                ("hIconSm", handle_t),
            ]

        self._wndproc_type = wndproc_type
        self._wndclass_struct = WNDCLASSEXW

        # kernel32
        kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        kernel32.GetModuleHandleW.restype = handle_t
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = dword_t

        # user32
        user32.DefWindowProcW.argtypes = [hwnd_t, uint_t, wparam, lparam]
        user32.DefWindowProcW.restype = lresult
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = ctypes.c_ushort
        user32.UnregisterClassW.argtypes = [ctypes.c_wchar_p, handle_t]
        user32.UnregisterClassW.restype = ctypes.c_int
        user32.CreateWindowExW.argtypes = [
            uint_t,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            uint_t,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            hwnd_t,
            handle_t,
            handle_t,
            handle_t,
        ]
        user32.CreateWindowExW.restype = hwnd_t
        user32.DestroyWindow.argtypes = [hwnd_t]
        user32.DestroyWindow.restype = ctypes.c_int
        user32.ShowWindow.argtypes = [hwnd_t, ctypes.c_int]
        user32.ShowWindow.restype = ctypes.c_int
        user32.UpdateWindow.argtypes = [hwnd_t]
        user32.UpdateWindow.restype = ctypes.c_int
        user32.SetWindowPos.argtypes = [
            hwnd_t,
            hwnd_t,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            uint_t,
        ]
        user32.SetWindowPos.restype = ctypes.c_int
        user32.SetWindowRgn.argtypes = [hwnd_t, handle_t, ctypes.c_int]
        user32.SetWindowRgn.restype = ctypes.c_int
        user32.GetWindowRect.argtypes = [hwnd_t, ctypes.POINTER(_RECT)]
        user32.GetWindowRect.restype = ctypes.c_int
        user32.IsWindow.argtypes = [hwnd_t]
        user32.IsWindow.restype = ctypes.c_int
        user32.IsWindowVisible.argtypes = [hwnd_t]
        user32.IsWindowVisible.restype = ctypes.c_int
        user32.IsIconic.argtypes = [hwnd_t]
        user32.IsIconic.restype = ctypes.c_int
        user32.SetTimer.argtypes = [hwnd_t, ctypes.c_size_t, uint_t, handle_t]
        user32.SetTimer.restype = ctypes.c_size_t
        user32.KillTimer.argtypes = [hwnd_t, ctypes.c_size_t]
        user32.KillTimer.restype = ctypes.c_int
        user32.PostMessageW.argtypes = [hwnd_t, uint_t, wparam, lparam]
        user32.PostMessageW.restype = ctypes.c_int
        user32.BeginPaint.argtypes = [hwnd_t, ctypes.POINTER(_PAINTSTRUCT)]
        user32.BeginPaint.restype = hdc_t
        user32.EndPaint.argtypes = [hwnd_t, ctypes.POINTER(_PAINTSTRUCT)]
        user32.EndPaint.restype = ctypes.c_int
        user32.DrawTextW.argtypes = [
            hdc_t,
            ctypes.c_wchar_p,
            ctypes.c_int,
            ctypes.POINTER(_RECT),
            uint_t,
        ]
        user32.DrawTextW.restype = ctypes.c_int
        user32.GetCursorPos.argtypes = [ctypes.POINTER(_POINT)]
        user32.GetCursorPos.restype = ctypes.c_int
        user32.SetCapture.argtypes = [hwnd_t]
        user32.SetCapture.restype = hwnd_t
        user32.ReleaseCapture.argtypes = []
        user32.ReleaseCapture.restype = ctypes.c_int
        user32.CreatePopupMenu.argtypes = []
        user32.CreatePopupMenu.restype = handle_t
        user32.AppendMenuW.argtypes = [handle_t, uint_t, ctypes.c_size_t, ctypes.c_wchar_p]
        user32.AppendMenuW.restype = ctypes.c_int
        user32.TrackPopupMenuEx.argtypes = [
            handle_t,
            uint_t,
            ctypes.c_int,
            ctypes.c_int,
            hwnd_t,
            handle_t,
        ]
        user32.TrackPopupMenuEx.restype = ctypes.c_int
        user32.DestroyMenu.argtypes = [handle_t]
        user32.DestroyMenu.restype = ctypes.c_int
        user32.SetForegroundWindow.argtypes = [hwnd_t]
        user32.SetForegroundWindow.restype = ctypes.c_int
        user32.LoadCursorW.argtypes = [handle_t, handle_t]
        user32.LoadCursorW.restype = handle_t
        user32.MonitorFromWindow.argtypes = [hwnd_t, dword_t]
        user32.MonitorFromWindow.restype = handle_t
        user32.GetMonitorInfoW.argtypes = [handle_t, ctypes.POINTER(_MONITORINFO)]
        user32.GetMonitorInfoW.restype = ctypes.c_int
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int

        get_dpi = getattr(user32, "GetDpiForWindow", None)
        if get_dpi is not None:
            get_dpi.argtypes = [hwnd_t]
            get_dpi.restype = uint_t

        get_window_text = getattr(user32, "GetWindowTextW", None)
        if get_window_text is not None:
            get_window_text.argtypes = [hwnd_t, ctypes.c_wchar_p, ctypes.c_int]
            get_window_text.restype = ctypes.c_int

        # gdi32
        gdi32.CreateRoundRectRgn.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        gdi32.CreateRoundRectRgn.restype = handle_t
        gdi32.CreateSolidBrush.argtypes = [dword_t]
        gdi32.CreateSolidBrush.restype = handle_t
        gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, dword_t]
        gdi32.CreatePen.restype = handle_t
        gdi32.CreateFontW.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            dword_t,
            dword_t,
            dword_t,
            dword_t,
            dword_t,
            dword_t,
            dword_t,
            dword_t,
            ctypes.c_wchar_p,
        ]
        gdi32.CreateFontW.restype = handle_t
        gdi32.SelectObject.argtypes = [hdc_t, handle_t]
        gdi32.SelectObject.restype = handle_t
        gdi32.DeleteObject.argtypes = [handle_t]
        gdi32.DeleteObject.restype = ctypes.c_int
        gdi32.RoundRect.argtypes = [
            hdc_t,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        gdi32.RoundRect.restype = ctypes.c_int
        gdi32.Ellipse.argtypes = [hdc_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        gdi32.Ellipse.restype = ctypes.c_int
        gdi32.SetBkMode.argtypes = [hdc_t, ctypes.c_int]
        gdi32.SetBkMode.restype = ctypes.c_int
        gdi32.SetTextColor.argtypes = [hdc_t, dword_t]
        gdi32.SetTextColor.restype = dword_t

        # optional dwmapi
        if dwmapi is not None:
            dwm_set = getattr(dwmapi, "DwmSetWindowAttribute", None)
            if dwm_set is not None:
                dwm_set.argtypes = [hwnd_t, dword_t, handle_t, dword_t]
                dwm_set.restype = ctypes.c_int32

    def _get_last_error(self) -> int:
        get_err = getattr(ctypes, "get_last_error", None)
        return int(get_err()) if callable(get_err) else 0

    def _query_dpi(self) -> int:
        get_dpi = getattr(self._user32, "GetDpiForWindow", None)
        if get_dpi is not None:
            with contextlib.suppress(Exception):
                dpi = int(get_dpi(ctypes.c_void_p(self._main_hwnd)))
                if dpi >= 48:
                    return dpi
        return 96

    def _get_window_rect(self, hwnd: int) -> tuple[int, int, int, int] | None:
        rc = _RECT()
        if not self._user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rc)):
            return None
        return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))

    def _get_work_rect(self) -> tuple[int, int, int, int] | None:
        with contextlib.suppress(Exception):
            hmon = self._user32.MonitorFromWindow(
                ctypes.c_void_p(self._main_hwnd),
                self.MONITOR_DEFAULTTONEAREST,
            )
            if hmon:
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if self._user32.GetMonitorInfoW(
                    ctypes.c_void_p(_as_handle_int(hmon)), ctypes.byref(mi)
                ):
                    rc = mi.rcWork
                    return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
        with contextlib.suppress(Exception):
            vx = int(self._user32.GetSystemMetrics(self.SM_XVIRTUALSCREEN))
            vy = int(self._user32.GetSystemMetrics(self.SM_YVIRTUALSCREEN))
            vw = int(self._user32.GetSystemMetrics(self.SM_CXVIRTUALSCREEN))
            vh = int(self._user32.GetSystemMetrics(self.SM_CYVIRTUALSCREEN))
            if vw > 0 and vh > 0:
                return (vx, vy, vx + vw, vy + vh)
        return None

    def _allocate_gdi_objects(self) -> None:
        gdi32 = self._gdi32
        bg_brush = gdi32.CreateSolidBrush(_PILL_BG_COLOR)
        border_pen = gdi32.CreatePen(self.PS_SOLID, 1, _PILL_BORDER_COLOR)
        dot_brush = gdi32.CreateSolidBrush(_PILL_DOT_COLOR)
        dot_pen = gdi32.CreatePen(self.PS_SOLID, 1, _PILL_DOT_COLOR)
        font_height = -max(10, round(12.5 * self._scale))
        font = gdi32.CreateFontW(
            font_height,
            0,
            0,
            0,
            self.FW_SEMIBOLD,
            0,
            0,
            0,
            self.DEFAULT_CHARSET,
            self.OUT_DEFAULT_PRECIS,
            self.CLIP_DEFAULT_PRECIS,
            self.CLEARTYPE_QUALITY,
            self.DEFAULT_PITCH | self.FF_SWISS,
            "Segoe UI",
        )
        self._bg_brush = _as_handle_int(bg_brush) or None
        self._border_pen = _as_handle_int(border_pen) or None
        self._dot_brush = _as_handle_int(dot_brush) or None
        self._dot_pen = _as_handle_int(dot_pen) or None
        self._font = _as_handle_int(font) or None

    def _release_gdi_objects(self) -> None:
        gdi32 = self._gdi32
        handles = (
            self._bg_brush,
            self._border_pen,
            self._dot_brush,
            self._dot_pen,
            self._font,
        )
        self._bg_brush = None
        self._border_pen = None
        self._dot_brush = None
        self._dot_pen = None
        self._font = None
        if gdi32 is None:
            return
        for handle in handles:
            if handle:
                with contextlib.suppress(Exception):
                    gdi32.DeleteObject(ctypes.c_void_p(handle))

    def _apply_rounded_region(self, hwnd_int: int) -> None:
        """Clip the window to a capsule region aligned with GDI ``RoundRect`` borders."""
        rgn = self._gdi32.CreateRoundRectRgn(
            0,
            0,
            self._width + 1,
            self._height + 1,
            self._height,
            self._height,
        )
        if rgn:
            rgn_int = _as_handle_int(rgn)
            # SetWindowRgn takes ownership of HRGN ONLY when it returns nonzero.
            applied = int(
                self._user32.SetWindowRgn(
                    ctypes.c_void_p(hwnd_int),
                    ctypes.c_void_p(rgn_int),
                    1,
                )
            )
            if applied:
                return
            with contextlib.suppress(Exception):
                self._gdi32.DeleteObject(ctypes.c_void_p(rgn_int))

        # Optional Windows 11 DWM rounded-corner fallback if SetWindowRgn failed.
        if self._dwmapi is not None:
            dwm_set = getattr(self._dwmapi, "DwmSetWindowAttribute", None)
            if dwm_set is not None:
                pref = ctypes.c_uint32(self.DWMWCP_ROUND)
                with contextlib.suppress(Exception):
                    dwm_set(
                        ctypes.c_void_p(hwnd_int),
                        self.DWMWA_WINDOW_CORNER_PREFERENCE,
                        ctypes.byref(pref),
                        ctypes.sizeof(pref),
                    )

    def create(self) -> int:
        """Create and show the Origin-owned floating pill on Origin's UI thread."""
        if self._require_win32 and sys.platform != "win32":
            raise RuntimeError("FloatingStatusPill requires Windows (win32).")

        if (
            self._injected_user32 is not None
            and self._injected_gdi32 is not None
            and self._injected_kernel32 is not None
        ):
            user32 = self._injected_user32
            gdi32 = self._injected_gdi32
            kernel32 = self._injected_kernel32
            dwmapi = self._injected_dwmapi
        elif sys.platform == "win32":
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            dwmapi = None
            with contextlib.suppress(OSError):
                dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        else:
            raise RuntimeError("FloatingStatusPill requires Windows (win32).")

        self._bind_win32_api(user32, gdi32, kernel32, dwmapi)
        self._user32 = user32
        self._gdi32 = gdi32
        self._kernel32 = kernel32
        self._dwmapi = dwmapi

        if not user32.IsWindow(ctypes.c_void_p(self._main_hwnd)):
            raise OSError(f"Origin main window handle {self._main_hwnd:#x} is not valid.")

        self._ui_thread_id = int(kernel32.GetCurrentThreadId())
        self._dpi = self._query_dpi()
        self._scale = self._dpi / 96.0
        self._width = max(1, round(_PILL_WIDTH_DIP * self._scale))
        self._height = max(1, round(_PILL_HEIGHT_DIP * self._scale))
        self._offset_x = -round((_PILL_RIGHT_GAP_DIP + _PILL_WIDTH_DIP) * self._scale)
        self._offset_y = round(_PILL_TOP_OFFSET_DIP * self._scale)
        self._user_moved = False

        main_rect = self._get_window_rect(self._main_hwnd)
        work_rect = self._get_work_rect()
        if main_rect is not None:
            init_x, init_y = compute_pill_position(
                main_rect,
                work_rect,
                pill_w=self._width,
                pill_h=self._height,
                offset_x=self._offset_x,
                offset_y=self._offset_y,
                clamp_to_main=True,
                main_margin_px=max(4, round(8 * self._scale)),
            )
        else:
            init_x, init_y = 0, 0

        def _wndproc(hwnd: Any, msg: int, wp: int, lp: int) -> int:
            try:
                return self._handle_message(hwnd, msg, wp, lp)
            except Exception as exc:
                append_bridge_log(
                    f"FloatingStatusPill wndproc error (msg={msg:#x}): {exc}",
                    log_path=self._log_path,
                )
                return int(user32.DefWindowProcW(hwnd, msg, wp, lp))

        self._wndproc_ref = self._wndproc_type(_wndproc)
        hinstance = kernel32.GetModuleHandleW(None)
        self._hinstance = _as_handle_int(hinstance) or None
        class_name = f"OriginMCPBridgePill_{os.getpid()}_{uuid.uuid4().hex}"
        hcursor = user32.LoadCursorW(None, ctypes.c_void_p(_IDC_ARROW))
        hcursor_int = _as_handle_int(hcursor)

        wc = self._wndclass_struct()
        wc.cbSize = ctypes.sizeof(self._wndclass_struct)
        wc.style = self.CS_HREDRAW | self.CS_VREDRAW
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = ctypes.c_void_p(self._hinstance)
        wc.hCursor = ctypes.c_void_p(hcursor_int) if hcursor_int else None
        wc.lpszClassName = class_name

        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            err = self._get_last_error()
            raise OSError(f"RegisterClassExW(FloatingStatusPill) failed with error {err}.")

        try:
            self._allocate_gdi_objects()
            hwnd = user32.CreateWindowExW(
                self.WS_EX_TOOLWINDOW | self.WS_EX_NOACTIVATE,
                class_name,
                "Origin MCP Bridge Status",
                self.WS_POPUP,
                init_x,
                init_y,
                self._width,
                self._height,
                ctypes.c_void_p(self._main_hwnd),
                None,
                ctypes.c_void_p(self._hinstance),
                None,
            )
            if not hwnd:
                create_err = self._get_last_error()
                raise OSError(
                    f"CreateWindowExW(FloatingStatusPill) failed with error {create_err}."
                )
        except Exception:
            self._release_gdi_objects()
            with contextlib.suppress(Exception):
                user32.UnregisterClassW(class_name, ctypes.c_void_p(self._hinstance))
            raise

        hwnd_int = _as_handle_int(hwnd)
        with _LIVE_PILL_WNDPROCS_LOCK:
            _LIVE_PILL_WNDPROCS[hwnd_int] = (self, self._wndproc_ref)

        with self._lock:
            self._class_name = class_name
            self._hwnd = hwnd_int
            self._pos = (init_x, init_y)
        self._destroy_done.clear()

        self._apply_rounded_region(hwnd_int)

        origin_visible = bool(
            user32.IsWindowVisible(ctypes.c_void_p(self._main_hwnd))
        ) and not bool(user32.IsIconic(ctypes.c_void_p(self._main_hwnd)))
        if origin_visible:
            user32.ShowWindow(ctypes.c_void_p(hwnd_int), self.SW_SHOWNOACTIVATE)
            user32.UpdateWindow(ctypes.c_void_p(hwnd_int))
            self._visible = True
        else:
            self._visible = False

        timer_id = user32.SetTimer(ctypes.c_void_p(hwnd_int), _PILL_TIMER_ID, self._poll_ms, None)
        self._timer_id = int(timer_id) if timer_id else None
        return hwnd_int

    def _handle_message(self, hwnd: Any, msg: int, wp: int, lp: int) -> int:
        user32 = self._user32
        hwnd_int = _as_handle_int(hwnd)
        hwnd_ptr = ctypes.c_void_p(hwnd_int) if hwnd_int else None
        if msg == self.WM_MOUSEACTIVATE:
            return self.MA_NOACTIVATE
        if msg == self.WM_ERASEBKGND:
            return 1
        if msg == self.WM_PAINT:
            self._on_paint(hwnd_int)
            return 0
        if msg == self.WM_TIMER:
            self._sync_with_owner()
            return 0
        if msg == self.WM_LBUTTONDOWN:
            self._on_lbutton_down(hwnd_int)
            return 0
        if msg == self.WM_MOUSEMOVE:
            self._on_mouse_move(hwnd_int)
            return 0
        if msg == self.WM_LBUTTONUP:
            self._on_lbutton_up()
            return 0
        if msg == self.WM_CAPTURECHANGED:
            self._dragging = False
            return 0
        if msg == self.WM_RBUTTONUP:
            self._on_rbutton_up(hwnd_int)
            return 0
        if msg == self.WM_ENDSESSION:
            # FloatingStatusPill is a top-level WS_POPUP window, so Windows delivers
            # broadcast WM_ENDSESSION here on logoff/restart/shutdown.
            if wp:
                self._notify_owner_close()
            return 0
        if msg == self.WM_DPICHANGED:
            self._on_dpi_changed(hwnd_int, wp, lp)
            return 0
        if msg == self.WM_APP_DESTROY:
            self._destroy_on_ui_thread(explicit=True)
            return 0
        if msg == self.WM_DESTROY:
            # Handle owner-triggered destruction gracefully as well as explicit teardown.
            # Defer UnregisterClassW and _destroy_done.set() to WM_NCDESTROY.
            with self._lock:
                timer_id = self._timer_id
                self._timer_id = None
                self._hwnd = None
                self._visible = False
                self._dragging = False
                explicit = self._explicit_destroy
            if timer_id is not None and hwnd_ptr is not None:
                with contextlib.suppress(Exception):
                    user32.KillTimer(hwnd_ptr, timer_id)
            self._release_gdi_objects()
            if not explicit:
                self._notify_owner_close()
            return 0
        if msg == self.WM_NCDESTROY:
            if hwnd_int:
                with _LIVE_PILL_WNDPROCS_LOCK:
                    _LIVE_PILL_WNDPROCS.pop(hwnd_int, None)
            res = int(user32.DefWindowProcW(hwnd_ptr, msg, wp, lp))
            with self._lock:
                class_name = self._class_name
                self._class_name = None
                hinstance = self._hinstance
            if class_name:
                with contextlib.suppress(Exception):
                    user32.UnregisterClassW(class_name, ctypes.c_void_p(hinstance))
            self._destroy_done.set()
            return res
        return int(user32.DefWindowProcW(hwnd_ptr, msg, wp, lp))

    def _on_dpi_changed(self, hwnd_int: int, wp: int, lp: int) -> None:
        new_dpi = wp & 0xFFFF
        if new_dpi < 48 or new_dpi == self._dpi:
            return
        old_scale = self._scale
        self._dpi = new_dpi
        self._scale = new_dpi / 96.0
        self._width = max(1, round(_PILL_WIDTH_DIP * self._scale))
        self._height = max(1, round(_PILL_HEIGHT_DIP * self._scale))
        if not self._user_moved:
            self._offset_x = -round((_PILL_RIGHT_GAP_DIP + _PILL_WIDTH_DIP) * self._scale)
            self._offset_y = round(_PILL_TOP_OFFSET_DIP * self._scale)
        elif old_scale > 0:
            ratio = self._scale / old_scale
            self._offset_x = round(self._offset_x * ratio)
            self._offset_y = round(self._offset_y * ratio)
        self._release_gdi_objects()
        self._allocate_gdi_objects()
        self._apply_rounded_region(hwnd_int)
        if lp:
            with contextlib.suppress(Exception):
                rc = _RECT.from_address(int(lp))
                self._user32.SetWindowPos(
                    ctypes.c_void_p(hwnd_int),
                    None,
                    int(rc.left),
                    int(rc.top),
                    self._width,
                    self._height,
                    self.SWP_NOACTIVATE | self.SWP_NOZORDER,
                )
                self._pos = (int(rc.left), int(rc.top))
                return
        self._user32.SetWindowPos(
            ctypes.c_void_p(hwnd_int),
            None,
            0,
            0,
            self._width,
            self._height,
            self.SWP_NOACTIVATE | self.SWP_NOZORDER | 0x0002,  # SWP_NOMOVE
        )

    def _on_paint(self, hwnd_int: int) -> None:
        user32 = self._user32
        gdi32 = self._gdi32
        hwnd_ptr = ctypes.c_void_p(hwnd_int)
        ps = _PAINTSTRUCT()
        hdc = user32.BeginPaint(hwnd_ptr, ctypes.byref(ps))
        hdc_int = _as_handle_int(hdc)
        if not hdc_int:
            return
        hdc_ptr = ctypes.c_void_p(hdc_int)
        try:
            old_brush = (
                _as_handle_int(gdi32.SelectObject(hdc_ptr, ctypes.c_void_p(self._bg_brush)))
                if self._bg_brush
                else 0
            )
            old_pen = (
                _as_handle_int(gdi32.SelectObject(hdc_ptr, ctypes.c_void_p(self._border_pen)))
                if self._border_pen
                else 0
            )
            old_font = (
                _as_handle_int(gdi32.SelectObject(hdc_ptr, ctypes.c_void_p(self._font)))
                if self._font
                else 0
            )
            try:
                # Pill capsule body + 1px emerald border
                gdi32.RoundRect(
                    hdc_ptr, 0, 0, self._width, self._height, self._height, self._height
                )

                # Status emerald dot
                if self._dot_brush:
                    gdi32.SelectObject(hdc_ptr, ctypes.c_void_p(self._dot_brush))
                if self._dot_pen:
                    gdi32.SelectObject(hdc_ptr, ctypes.c_void_p(self._dot_pen))
                dot_d = max(6, round(8 * self._scale))
                dot_x = max(6, round(11 * self._scale))
                dot_y = (self._height - dot_d) // 2
                gdi32.Ellipse(hdc_ptr, dot_x, dot_y, dot_x + dot_d, dot_y + dot_d)

                # Crisp ClearType label "MCP ON"
                gdi32.SetBkMode(hdc_ptr, self.TRANSPARENT)
                gdi32.SetTextColor(hdc_ptr, _PILL_TEXT_COLOR)
                text_left = dot_x + dot_d + max(4, round(6 * self._scale))
                text_right = max(text_left + 1, self._width - max(4, round(8 * self._scale)))
                text_rc = _RECT(text_left, 0, text_right, self._height)
                user32.DrawTextW(
                    hdc_ptr,
                    _PILL_TEXT,
                    -1,
                    ctypes.byref(text_rc),
                    self.DT_LEFT | self.DT_VCENTER | self.DT_SINGLELINE | self.DT_NOPREFIX,
                )
            finally:
                if old_font:
                    gdi32.SelectObject(hdc_ptr, ctypes.c_void_p(old_font))
                if old_pen:
                    gdi32.SelectObject(hdc_ptr, ctypes.c_void_p(old_pen))
                if old_brush:
                    gdi32.SelectObject(hdc_ptr, ctypes.c_void_p(old_brush))
        finally:
            user32.EndPaint(hwnd_ptr, ctypes.byref(ps))

    def _sync_with_owner(self) -> None:
        """Follow Origin window move/resize/minimize and self-destroy if Origin closes."""
        with self._lock:
            hwnd = self._hwnd
        if hwnd is None or self._dragging:
            return

        user32 = self._user32
        main_ptr = ctypes.c_void_p(self._main_hwnd)
        if not user32.IsWindow(main_ptr):
            self._destroy_on_ui_thread(explicit=False)
            self._notify_owner_close()
            return

        pill_ptr = ctypes.c_void_p(hwnd)
        iconic = bool(user32.IsIconic(main_ptr))
        owner_visible = bool(user32.IsWindowVisible(main_ptr))
        if iconic or not owner_visible:
            if self._visible:
                user32.ShowWindow(pill_ptr, self.SW_HIDE)
                self._visible = False
            return

        main_rect = self._get_window_rect(self._main_hwnd)
        if main_rect is None:
            return
        work_rect = self._get_work_rect()
        new_x, new_y = compute_pill_position(
            main_rect,
            work_rect,
            pill_w=self._width,
            pill_h=self._height,
            offset_x=self._offset_x,
            offset_y=self._offset_y,
            clamp_to_main=not self._user_moved,
            main_margin_px=max(4, round(8 * self._scale)),
        )
        if not self._visible:
            user32.SetWindowPos(
                pill_ptr,
                None,
                new_x,
                new_y,
                0,
                0,
                self.SWP_NOACTIVATE | self.SWP_NOZORDER | self.SWP_NOSIZE,
            )
            user32.ShowWindow(pill_ptr, self.SW_SHOWNOACTIVATE)
            self._pos = (new_x, new_y)
            self._visible = True
        elif (new_x, new_y) != self._pos:
            user32.SetWindowPos(
                pill_ptr,
                None,
                new_x,
                new_y,
                0,
                0,
                self.SWP_NOACTIVATE | self.SWP_NOZORDER | self.SWP_NOSIZE,
            )
            self._pos = (new_x, new_y)

    def _update_offset_from_pos(self, x: int, y: int) -> None:
        main_rect = self._get_window_rect(self._main_hwnd)
        if main_rect is None:
            return
        work_rect = self._get_work_rect()
        anchor_right, anchor_top = _pill_anchor_point(main_rect, work_rect)
        self._offset_x = x - anchor_right
        self._offset_y = y - anchor_top
        self._user_moved = True

    def _on_lbutton_down(self, hwnd_int: int) -> None:
        pt = _POINT()
        if not self._user32.GetCursorPos(ctypes.byref(pt)):
            return
        win_rect = self._get_window_rect(hwnd_int)
        start_pos = (win_rect[0], win_rect[1]) if win_rect is not None else self._pos
        self._dragging = True
        self._drag_cursor_start = (int(pt.x), int(pt.y))
        self._drag_win_start = start_pos
        self._user32.SetCapture(ctypes.c_void_p(hwnd_int))

    def _on_mouse_move(self, hwnd_int: int) -> None:
        if not self._dragging:
            return
        pt = _POINT()
        if not self._user32.GetCursorPos(ctypes.byref(pt)):
            return
        dx = int(pt.x) - self._drag_cursor_start[0]
        dy = int(pt.y) - self._drag_cursor_start[1]
        raw_x = self._drag_win_start[0] + dx
        raw_y = self._drag_win_start[1] + dy
        work_rect = self._get_work_rect()
        new_x, new_y = _clamp_to_bounds(
            raw_x,
            raw_y,
            pill_w=self._width,
            pill_h=self._height,
            work_rect=work_rect,
        )
        self._user32.SetWindowPos(
            ctypes.c_void_p(hwnd_int),
            None,
            new_x,
            new_y,
            0,
            0,
            self.SWP_NOACTIVATE | self.SWP_NOZORDER | self.SWP_NOSIZE,
        )
        self._pos = (new_x, new_y)
        self._update_offset_from_pos(new_x, new_y)

    def _on_lbutton_up(self) -> None:
        if not self._dragging:
            return
        self._dragging = False
        with contextlib.suppress(Exception):
            self._user32.ReleaseCapture()
        self._update_offset_from_pos(self._pos[0], self._pos[1])

    def _notify_owner_close(self) -> None:
        """Invoke ``on_owner_close`` at most once when Origin's main window closes."""
        with self._lock:
            if self._explicit_destroy or self._owner_close_notified:
                return
            self._owner_close_notified = True
            cb = self._on_owner_close
        if cb is not None:
            try:
                cb()
            except Exception as exc:
                append_bridge_log(
                    f"FloatingStatusPill owner-close callback error: {exc}",
                    log_path=self._log_path,
                )

    def _read_owner_title(self) -> str:
        get_text = getattr(self._user32, "GetWindowTextW", None)
        if get_text is None:
            return ""
        with contextlib.suppress(Exception):
            buf = ctypes.create_unicode_buffer(512)
            nchars = int(get_text(ctypes.c_void_p(self._main_hwnd), buf, 512))
            if nchars > 0:
                return buf.value
        return ""

    def _count_registered_instances(self) -> int:
        inst_dir = (
            self._instances_dir
            if self._instances_dir is not None
            else default_bridge_instances_dir()
        )
        pids: set[int] = set()
        candidates: list[Path] = []
        with contextlib.suppress(OSError):
            if inst_dir.is_dir():
                candidates.extend(p for p in inst_dir.glob("bridge-*.json") if p.is_file())
        if self._instances_dir is None:
            legacy_path = inst_dir.parent / "bridge.json"
            if legacy_path.is_file():
                candidates.append(legacy_path)
        for path in candidates:
            with contextlib.suppress(OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("pid") is not None:
                    pids.add(int(raw["pid"]))
        return max(1, len(pids))

    def _resolve_menu_info(self) -> tuple[str, int, int, int]:
        project_name = ""
        project_path = ""
        pid = self._pid
        port = self._port
        instance_count: int | None = None

        if self._get_status_info is not None:
            with contextlib.suppress(Exception):
                info = self._get_status_info()
                if isinstance(info, dict):
                    project_name = str(info.get("project_name") or "").strip()
                    project_path = str(info.get("project_path") or "").strip()
                    if info.get("pid") is not None:
                        pid = int(info["pid"])
                    if info.get("port") is not None:
                        port = int(info["port"])
                    if info.get("instance_count") is not None:
                        instance_count = int(info["instance_count"])

        if not project_name:
            project_name = format_project_display_name(
                project_path,
                window_title=self._read_owner_title(),
            )
        if instance_count is None:
            instance_count = self._count_registered_instances()
        return project_name, pid, port, max(1, instance_count)

    def _on_rbutton_up(self, hwnd_int: int) -> None:
        user32 = self._user32
        hwnd_ptr = ctypes.c_void_p(hwnd_int)
        if self._dragging:
            self._dragging = False
            with contextlib.suppress(Exception):
                user32.ReleaseCapture()

        pt = _POINT()
        if not user32.GetCursorPos(ctypes.byref(pt)):
            pt.x, pt.y = self._pos[0], self._pos[1] + self._height

        hmenu = user32.CreatePopupMenu()
        hmenu_int = _as_handle_int(hmenu)
        if not hmenu_int:
            return

        project_name, pid, port, instance_count = self._resolve_menu_info()
        project_line = f"当前项目: {_truncate_menu_text(project_name)}"
        conn_line = f"PID {pid} · 端口 {port}"
        if instance_count > 1:
            conn_line = f"{conn_line} · 共 {instance_count} 个连接"

        selected_cmd = 0
        try:
            menu_ptr = ctypes.c_void_p(hmenu_int)
            user32.AppendMenuW(
                menu_ptr,
                self.MF_STRING | self.MF_GRAYED | self.MF_DISABLED,
                self.CMD_INFO_PROJECT,
                project_line,
            )
            user32.AppendMenuW(
                menu_ptr,
                self.MF_STRING | self.MF_GRAYED | self.MF_DISABLED,
                self.CMD_INFO_CONN,
                conn_line,
            )
            if self._on_stop is not None:
                user32.AppendMenuW(menu_ptr, self.MF_SEPARATOR, 0, None)
                user32.AppendMenuW(
                    menu_ptr,
                    self.MF_STRING,
                    self.CMD_STOP,
                    "停止当前窗口 Bridge",
                )

            # Required by Win32 TrackPopupMenuEx so clicking outside dismisses the menu cleanly.
            with contextlib.suppress(Exception):
                user32.SetForegroundWindow(hwnd_ptr)
            selected_cmd = int(
                user32.TrackPopupMenuEx(
                    menu_ptr,
                    self.TPM_LEFTALIGN
                    | self.TPM_TOPALIGN
                    | self.TPM_RIGHTBUTTON
                    | self.TPM_NONOTIFY
                    | self.TPM_RETURNCMD,
                    int(pt.x),
                    int(pt.y),
                    hwnd_ptr,
                    None,
                )
            )
            with contextlib.suppress(Exception):
                user32.PostMessageW(hwnd_ptr, self.WM_NULL, 0, 0)
        finally:
            with contextlib.suppress(Exception):
                user32.DestroyMenu(ctypes.c_void_p(hmenu_int))

        if selected_cmd == self.CMD_STOP and self._on_stop is not None:
            stop_cb = self._on_stop

            def _run_stop() -> None:
                try:
                    stop_cb()
                except Exception as exc:
                    append_bridge_log(
                        f"FloatingStatusPill stop callback error: {exc}",
                        log_path=self._log_path,
                    )

            # Defer stop off WM_RBUTTONUP so DestroyWindow/UnregisterClassW and IO-thread join
            # never execute synchronously inside pill_hwnd's own WNDPROC unwind.
            threading.Thread(
                target=_run_stop,
                name="origin-mcp-pill-stop",
                daemon=True,
            ).start()

    def _destroy_on_ui_thread(self, *, explicit: bool = True) -> None:
        with self._lock:
            if explicit:
                self._explicit_destroy = True
            hwnd = self._hwnd
            self._hwnd = None
            timer_id = self._timer_id
            self._timer_id = None
            hinstance = self._hinstance
            self._visible = False
            self._dragging = False

        if self._user32 is not None and hwnd is not None:
            hwnd_ptr = ctypes.c_void_p(hwnd)
            if timer_id is not None:
                with contextlib.suppress(Exception):
                    self._user32.KillTimer(hwnd_ptr, timer_id)
            with contextlib.suppress(Exception):
                self._user32.DestroyWindow(hwnd_ptr)
        self._release_gdi_objects()
        with self._lock:
            class_name = self._class_name
            self._class_name = None
        if self._user32 is not None and class_name:
            with contextlib.suppress(Exception):
                self._user32.UnregisterClassW(class_name, ctypes.c_void_p(hinstance))
        self._destroy_done.set()

    def destroy(self) -> None:
        """Idempotently and thread-safely destroy the floating pill and release all resources."""
        with self._lock:
            self._explicit_destroy = True
            hwnd = self._hwnd
            if hwnd is None:
                self._destroy_done.set()
                return

        if self._user32 is not None and self._kernel32 is not None:
            with contextlib.suppress(Exception):
                curr_tid = int(self._kernel32.GetCurrentThreadId())
                if curr_tid == self._ui_thread_id:
                    self._destroy_on_ui_thread(explicit=True)
                else:
                    posted = self._user32.PostMessageW(
                        ctypes.c_void_p(hwnd),
                        self.WM_APP_DESTROY,
                        0,
                        0,
                    )
                    if posted:
                        self._destroy_done.wait(timeout=2.0)


class BridgeStatusIndicator:
    """Manages the Origin-owned floating status pill lifecycle."""

    def __init__(
        self,
        *,
        user32: Any | None = None,
        gdi32: Any | None = None,
        kernel32: Any | None = None,
        dwmapi: Any | None = None,
        require_win32: bool = True,
        log_path: Path | None = None,
        instances_dir: Path | None = None,
    ) -> None:
        self._injected_user32 = user32
        self._injected_gdi32 = gdi32
        self._injected_kernel32 = kernel32
        self._injected_dwmapi = dwmapi
        self._require_win32 = require_win32
        self._log_path = log_path
        self._instances_dir = instances_dir
        self._pill: FloatingStatusPill | None = None

    @property
    def pill(self) -> FloatingStatusPill | None:
        """Return the active floating status pill instance, if created."""
        return self._pill

    def activate(
        self,
        *,
        port: int,
        main_hwnd: int | None = None,
        pid: int | None = None,
        on_stop: Callable[[], None] | None = None,
        on_owner_close: Callable[[], None] | None = None,
        get_status_info: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        """Create and attach the Origin-owned floating status pill."""
        if not main_hwnd:
            return
        if (
            self._require_win32
            and sys.platform != "win32"
            and (
                self._injected_user32 is None
                or self._injected_gdi32 is None
                or self._injected_kernel32 is None
            )
        ):
            return

        if self._pill is not None:
            with contextlib.suppress(Exception):
                self._pill.destroy()
            self._pill = None

        try:
            pill = FloatingStatusPill(
                main_hwnd=main_hwnd,
                port=port,
                pid=pid,
                on_stop=on_stop,
                on_owner_close=on_owner_close,
                get_status_info=get_status_info,
                instances_dir=self._instances_dir,
                user32=self._injected_user32,
                gdi32=self._injected_gdi32,
                kernel32=self._injected_kernel32,
                dwmapi=self._injected_dwmapi,
                require_win32=self._require_win32,
                log_path=self._log_path,
            )
            pill.create()
            self._pill = pill
        except Exception as exc:
            self._pill = None
            append_bridge_log(
                f"Floating status pill creation failed (bridge remains active): {exc}",
                log_path=self._log_path,
            )

    def deactivate(self) -> None:
        """Destroy the floating status pill and release all Win32/GDI resources."""
        pill = self._pill
        self._pill = None
        if pill is not None:
            with contextlib.suppress(Exception):
                pill.destroy()
