"""Pure-stdlib Windows UX helpers for the Origin MCP Bridge single-toggle App.

Provides:
- File logging (``bridge.log``) so Launch.ogs never triggers Origin's Script Window via ``print()``.
- Native Windows ``MessageBoxW`` confirmation/error dialogs.
- Live connected-state indicator:
  - Windows System Tray icon (``Shell_NotifyIconW``) with hover tooltip
    ``"Origin MCP Bridge: Running (port N)"`` (removed cleanly on stop).
"""

from __future__ import annotations

import contextlib
import ctypes
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from origin_mcp.bridge.wire import default_bridge_temp_dir

_TRAY_ICON_ID = 0x4F4D  # 'OM'
_NIM_ADD = 0x00000000
_NIM_DELETE = 0x00000002
_NIF_ICON = 0x00000002
_NIF_TIP = 0x00000004
_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x00000010
_LR_DEFAULTSIZE = 0x00000040
_IDI_APPLICATION = 32512

MB_OK = 0x00000000
MB_ICONERROR = 0x00000010
MB_ICONINFORMATION = 0x00000040
MB_SETFOREGROUND = 0x00010000


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("hWnd", ctypes.c_void_p),
        ("uID", ctypes.c_uint32),
        ("uFlags", ctypes.c_uint32),
        ("uCallbackMessage", ctypes.c_uint32),
        ("hIcon", ctypes.c_void_p),
        ("szTip", ctypes.c_wchar * 128),
        ("dwState", ctypes.c_uint32),
        ("dwStateMask", ctypes.c_uint32),
        ("szInfo", ctypes.c_wchar * 256),
        ("uTimeoutOrVersion", ctypes.c_uint32),
        ("szInfoTitle", ctypes.c_wchar * 64),
        ("dwInfoFlags", ctypes.c_uint32),
        ("guidItem", _GUID),
        ("hBalloonIcon", ctypes.c_void_p),
    ]


def default_bridge_log_path() -> Path:
    """Return the default ``bridge.log`` path next to ``bridge.json``."""
    return default_bridge_temp_dir() / "origin-mcp" / "bridge.log"


def append_bridge_log(message: str, *, log_path: Path | None = None) -> None:
    """Append a UTF-8 timestamped log entry without ever writing to Origin's Script Window."""
    target = log_path if log_path is not None else default_bridge_log_path()
    with contextlib.suppress(OSError):
        target.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with target.open("a", encoding="utf-8") as handle:
            handle.write(f"[{ts}] {message.rstrip()}\n")


def _bind_ux_win32_api(user32: Any, shell32: Any | None = None) -> None:
    """Bind x64-safe ``argtypes`` / ``restype`` for native Windows UX APIs."""
    hwnd_t = ctypes.c_void_p
    user32.MessageBoxW.argtypes = [hwnd_t, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
    user32.MessageBoxW.restype = ctypes.c_int
    user32.LoadImageW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_wchar_p,
        ctypes.c_uint,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    user32.LoadImageW.restype = ctypes.c_void_p
    user32.LoadIconW.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.LoadIconW.restype = ctypes.c_void_p
    user32.DestroyIcon.argtypes = [ctypes.c_void_p]
    user32.DestroyIcon.restype = ctypes.c_int
    if shell32 is not None:
        shell32.Shell_NotifyIconW.argtypes = [ctypes.c_uint32, ctypes.POINTER(_NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = ctypes.c_int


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


class BridgeStatusIndicator:
    """Manages the live Windows system tray icon while the bridge is running."""

    def __init__(
        self,
        *,
        tray_ico_path: Path | None = None,
        user32: Any | None = None,
        shell32: Any | None = None,
        require_win32: bool = True,
    ) -> None:
        self._tray_ico_path = tray_ico_path
        self._injected_user32 = user32
        self._injected_shell32 = shell32
        self._require_win32 = require_win32

        self._user32: Any = None
        self._shell32: Any = None
        self._tray_hwnd: int | None = None
        self._hicon: int | None = None
        self._owns_hicon = False
        self._tray_added = False

    def _ensure_apis(self) -> bool:
        if self._user32 is not None and self._shell32 is not None:
            return True
        if self._injected_user32 is not None and self._injected_shell32 is not None:
            self._user32 = self._injected_user32
            self._shell32 = self._injected_shell32
            _bind_ux_win32_api(self._user32, self._shell32)
            return True
        if self._require_win32 and sys.platform != "win32":
            return False
        if sys.platform == "win32":
            self._user32 = ctypes.WinDLL("user32", use_last_error=True)
            self._shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            _bind_ux_win32_api(self._user32, self._shell32)
            return True
        return False

    def activate(
        self,
        *,
        port: int,
        tray_hwnd: int | None,
    ) -> None:
        """Add the Windows system tray icon anchored to the hidden message-only HWND."""
        if not self._ensure_apis():
            return
        user32 = self._user32
        shell32 = self._shell32

        if tray_hwnd:
            self._tray_hwnd = tray_hwnd
            with contextlib.suppress(Exception):
                hicon: Any = None
                owns = False
                if self._tray_ico_path is not None and self._tray_ico_path.is_file():
                    hicon = user32.LoadImageW(
                        None,
                        str(self._tray_ico_path),
                        _IMAGE_ICON,
                        0,
                        0,
                        _LR_LOADFROMFILE | _LR_DEFAULTSIZE,
                    )
                    if hicon:
                        owns = True
                if not hicon:
                    hicon = user32.LoadIconW(None, ctypes.c_void_p(_IDI_APPLICATION))
                    owns = False

                nid = _NOTIFYICONDATAW()
                nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
                nid.hWnd = ctypes.c_void_p(tray_hwnd)
                nid.uID = _TRAY_ICON_ID
                nid.uFlags = _NIF_ICON | _NIF_TIP
                nid.hIcon = ctypes.c_void_p(int(hicon)) if hicon else None
                nid.szTip = f"Origin MCP Bridge: Running (port {port})"[:127]

                if shell32.Shell_NotifyIconW(_NIM_ADD, ctypes.byref(nid)):
                    self._tray_added = True
                    self._hicon = int(hicon) if hicon else None
                    self._owns_hicon = owns
                elif owns and hicon:
                    user32.DestroyIcon(ctypes.c_void_p(int(hicon)))

    def deactivate(self) -> None:
        """Remove the Windows system tray icon and release its ``HICON`` cleanly."""
        if not self._ensure_apis():
            return
        user32 = self._user32
        shell32 = self._shell32

        if self._tray_added and self._tray_hwnd:
            with contextlib.suppress(Exception):
                nid = _NOTIFYICONDATAW()
                nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
                nid.hWnd = ctypes.c_void_p(self._tray_hwnd)
                nid.uID = _TRAY_ICON_ID
                shell32.Shell_NotifyIconW(_NIM_DELETE, ctypes.byref(nid))
            self._tray_added = False

        if self._owns_hicon and self._hicon:
            with contextlib.suppress(Exception):
                user32.DestroyIcon(ctypes.c_void_p(self._hicon))
            self._hicon = None
            self._owns_hicon = False
