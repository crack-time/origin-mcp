"""Strict mock-Win32 tests for the Origin-owned FloatingStatusPill and toggle_bridge lifecycle."""

from __future__ import annotations

import ctypes
import importlib.util
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from origin_mcp.bridge import server as bridge_server
from origin_mcp.bridge.dispatcher import ThreadPumpDispatcher
from origin_mcp.bridge.installer import APP_NAME, install_bridge_apps
from origin_mcp.bridge.server import (
    OriginBridgeServer,
    get_active_bridge,
    start_bridge,
    stop_bridge,
)
from origin_mcp.bridge.ux import (
    _LIVE_PILL_WNDPROCS,
    BridgeStatusIndicator,
    FloatingStatusPill,
    compute_pill_position,
)

WS_EX_TOPMOST = 0x00000008


class _StrictWin32Fn:
    """Fake ctypes function asserting ``argtypes`` and ``restype`` are declared BEFORE any call."""

    def __init__(self, name: str, impl: Any) -> None:
        self.name = name
        self._impl = impl
        self.argtypes: Any = None
        self.restype: Any = None
        self.calls: list[tuple[Any, ...]] = []

    def __call__(self, *args: Any) -> Any:
        assert self.argtypes is not None, f"{self.name}.argtypes was NOT set before call!"
        assert self.restype is not None, f"{self.name}.restype was NOT set before call!"
        self.calls.append(args)
        return self._impl(*args)


def _as_int(val: Any) -> int:
    if isinstance(val, ctypes.c_void_p):
        return int(val.value or 0)
    return int(val or 0)


class _FakePillWin32Env:
    """Simulated 64-bit Windows user32/gdi32/kernel32/shell32/dwmapi environment for pill tests."""

    def __init__(self) -> None:
        self.ui_tid = 4001
        self.current_tid_fn: Any = lambda: self.ui_tid
        self.hmodule_64bit = 0x00007FF712340000
        self.main_hwnd = 0x0000000200010000
        self.tray_hwnd = 0x0000000200010002
        self.next_hwnd = 0x0000000200020000
        self.next_gdi = 0x0000000300010000
        self.next_menu = 0x0000000400010000
        self.hdc_value = 0x0000000500010000
        self.hmon_value = 0x0000000600010000

        # Origin main window simulated state
        self.dpi = 96
        self.main_rect = (100, 60, 1500, 960)
        self.work_rect = (0, 0, 1920, 1040)
        self.main_valid = True
        self.main_visible = True
        self.main_iconic = False

        # Cursor & menu interaction state
        self.cursor_pos = (1300, 75)
        self.menu_return_cmd = 0

        # Failure injection knobs
        self.fail_register_class = False
        self.fail_create_window = False
        self.fail_set_window_rgn = False

        # Recorded Win32 state & calls
        self.registered_classes: dict[str, Any] = {}
        self.windows: dict[int, dict[str, Any]] = {}
        self.window_rects: dict[int, tuple[int, int, int, int]] = {}
        self.posted_messages: list[tuple[int, int, int, int]] = []
        self.show_window_calls: list[tuple[int, int]] = []
        self.set_window_pos_calls: list[tuple[int, int, int, int, int]] = []
        self.set_window_rgn_calls: list[tuple[int, int, int]] = []
        self.dwm_calls: list[tuple[int, int, int]] = []
        self.capture_hwnd: int | None = None
        self.capture_releases = 0
        self.foreground_calls: list[int] = []
        self.menus_created: dict[int, list[tuple[int, int, str | None]]] = {}
        self.menus_destroyed: list[int] = []
        self.gdi_live: dict[int, str] = {}
        self.gdi_deleted: list[int] = []
        self.round_rect_calls: list[tuple[int, int, int, int, int, int]] = []
        self.ellipse_calls: list[tuple[int, int, int, int]] = []
        self.drawn_texts: list[str] = []
        self.tray_ops: list[tuple[int, str]] = []
        self.destroyed_icons: list[int] = []
        self.timers_active: set[tuple[int, int]] = set()

        self.kernel32 = self._build_kernel32()
        self.gdi32 = self._build_gdi32()
        self.user32 = self._build_user32()
        self.shell32 = self._build_shell32()
        self.dwmapi = self._build_dwmapi()

    def _alloc_gdi(self, kind: str) -> int:
        handle = self.next_gdi
        self.next_gdi += 1
        self.gdi_live[handle] = kind
        return handle

    def _build_kernel32(self) -> Any:
        env = self

        class _Kernel32:
            GetModuleHandleW = _StrictWin32Fn(
                "kernel32.GetModuleHandleW", lambda _name: env.hmodule_64bit
            )
            GetCurrentThreadId = _StrictWin32Fn(
                "kernel32.GetCurrentThreadId", lambda: env.current_tid_fn()
            )

        return _Kernel32()

    def _build_gdi32(self) -> Any:
        env = self

        def _delete_obj(handle_ptr: Any) -> int:
            h = _as_int(handle_ptr)
            env.gdi_deleted.append(h)
            env.gdi_live.pop(h, None)
            return 1

        def _round_rect(_hdc: Any, x1: int, y1: int, x2: int, y2: int, rw: int, rh: int) -> int:
            env.round_rect_calls.append((x1, y1, x2, y2, rw, rh))
            return 1

        def _ellipse(_hdc: Any, x1: int, y1: int, x2: int, y2: int) -> int:
            env.ellipse_calls.append((x1, y1, x2, y2))
            return 1

        class _Gdi32:
            CreateRoundRectRgn = _StrictWin32Fn(
                "gdi32.CreateRoundRectRgn",
                lambda x1, y1, x2, y2, rw, rh: env._alloc_gdi(f"rgn:{x1},{y1},{x2},{y2},{rw},{rh}"),
            )
            CreateSolidBrush = _StrictWin32Fn(
                "gdi32.CreateSolidBrush", lambda color: env._alloc_gdi(f"brush:{color:#08x}")
            )
            CreatePen = _StrictWin32Fn(
                "gdi32.CreatePen", lambda st, w, color: env._alloc_gdi(f"pen:{st},{w},{color:#08x}")
            )
            CreateFontW = _StrictWin32Fn(
                "gdi32.CreateFontW", lambda *args: env._alloc_gdi(f"font:{args[-1]}")
            )
            SelectObject = _StrictWin32Fn("gdi32.SelectObject", lambda _hdc, _obj: 0x000000039999)
            DeleteObject = _StrictWin32Fn("gdi32.DeleteObject", _delete_obj)
            RoundRect = _StrictWin32Fn("gdi32.RoundRect", _round_rect)
            Ellipse = _StrictWin32Fn("gdi32.Ellipse", _ellipse)
            SetBkMode = _StrictWin32Fn("gdi32.SetBkMode", lambda _hdc, _mode: 1)
            SetTextColor = _StrictWin32Fn("gdi32.SetTextColor", lambda _hdc, color: color)

        return _Gdi32()

    def _build_user32(self) -> Any:
        env = self

        def _register_class(wc_ptr: Any) -> int:
            if env.fail_register_class:
                return 0
            wc = wc_ptr._obj
            cname = str(wc.lpszClassName)
            if cname in env.registered_classes:
                return 0
            env.registered_classes[cname] = wc.lpfnWndProc
            return 1

        def _unregister_class(cname: str, _hinst: Any) -> int:
            return 1 if env.registered_classes.pop(str(cname), None) is not None else 0

        def _create_window(
            ex_style: int,
            cname: str,
            title: str,
            style: int,
            x: int,
            y: int,
            w: int,
            h: int,
            owner: Any,
            menu: Any,
            hinst: Any,
            param: Any,
        ) -> int:
            if env.fail_create_window:
                return 0
            wndproc = env.registered_classes[str(cname)]
            hwnd = env.next_hwnd
            env.next_hwnd += 1
            env.windows[hwnd] = {
                "class_name": str(cname),
                "title": str(title),
                "ex_style": int(ex_style),
                "style": int(style),
                "owner": _as_int(owner),
                "width": int(w),
                "height": int(h),
                "wndproc": wndproc,
            }
            env.window_rects[hwnd] = (int(x), int(y), int(x + w), int(y + h))
            return hwnd

        def _destroy_window(hwnd_ptr: Any) -> int:
            hwnd = _as_int(hwnd_ptr)
            entry = env.windows.pop(hwnd, None)
            if entry is None:
                return 0
            env.window_rects.pop(hwnd, None)
            wndproc = entry["wndproc"]
            wndproc(hwnd, FloatingStatusPill.WM_DESTROY, 0, 0)
            wndproc(hwnd, FloatingStatusPill.WM_NCDESTROY, 0, 0)
            return 1

        def _show_window(hwnd_ptr: Any, cmd: int) -> int:
            hwnd = _as_int(hwnd_ptr)
            env.show_window_calls.append((hwnd, int(cmd)))
            return 1

        def _update_window(hwnd_ptr: Any) -> int:
            hwnd = _as_int(hwnd_ptr)
            entry = env.windows.get(hwnd)
            if entry is not None:
                entry["wndproc"](hwnd, FloatingStatusPill.WM_PAINT, 0, 0)
            return 1

        def _set_window_pos(
            hwnd_ptr: Any,
            _after: Any,
            x: int,
            y: int,
            _cx: int,
            _cy: int,
            flags: int,
        ) -> int:
            hwnd = _as_int(hwnd_ptr)
            env.set_window_pos_calls.append((hwnd, int(x), int(y), _as_int(_after), int(flags)))
            if hwnd in env.windows:
                w = env.windows[hwnd]["width"]
                h = env.windows[hwnd]["height"]
                env.window_rects[hwnd] = (int(x), int(y), int(x + w), int(y + h))
            return 1

        def _set_window_rgn(hwnd_ptr: Any, rgn_ptr: Any, redraw: int) -> int:
            hwnd = _as_int(hwnd_ptr)
            rgn = _as_int(rgn_ptr)
            env.set_window_rgn_calls.append((hwnd, rgn, int(redraw)))
            if env.fail_set_window_rgn:
                return 0
            # OS assumes ownership of HRGN when SetWindowRgn succeeds.
            env.gdi_live.pop(rgn, None)
            return 1

        def _get_window_rect(hwnd_ptr: Any, rc_ptr: Any) -> int:
            hwnd = _as_int(hwnd_ptr)
            if hwnd == env.main_hwnd:
                rect = env.main_rect
            elif hwnd in env.window_rects:
                rect = env.window_rects[hwnd]
            else:
                return 0
            rc = rc_ptr._obj
            rc.left, rc.top, rc.right, rc.bottom = rect
            return 1

        def _is_window(hwnd_ptr: Any) -> int:
            hwnd = _as_int(hwnd_ptr)
            if hwnd == env.main_hwnd:
                return int(env.main_valid)
            return int(hwnd in env.windows)

        def _is_window_visible(hwnd_ptr: Any) -> int:
            hwnd = _as_int(hwnd_ptr)
            if hwnd == env.main_hwnd:
                return int(env.main_visible)
            return int(hwnd in env.windows)

        def _is_iconic(hwnd_ptr: Any) -> int:
            hwnd = _as_int(hwnd_ptr)
            if hwnd == env.main_hwnd:
                return int(env.main_iconic)
            return 0

        def _set_timer(hwnd_ptr: Any, tid: int, _ms: int, _proc: Any) -> int:
            env.timers_active.add((_as_int(hwnd_ptr), int(tid)))
            return int(tid)

        def _kill_timer(hwnd_ptr: Any, tid: int) -> int:
            env.timers_active.discard((_as_int(hwnd_ptr), int(tid)))
            return 1

        def _post_message(hwnd_ptr: Any, msg: int, wp: int, lp: int) -> int:
            env.posted_messages.append((_as_int(hwnd_ptr), int(msg), int(wp), int(lp)))
            return 1

        def _begin_paint(_hwnd_ptr: Any, ps_ptr: Any) -> int:
            ps_ptr._obj.hdc = env.hdc_value
            return env.hdc_value

        def _draw_text(_hdc: Any, text: str, _count: int, _rc: Any, _fmt: int) -> int:
            env.drawn_texts.append(str(text))
            return 16

        def _get_cursor_pos(pt_ptr: Any) -> int:
            pt = pt_ptr._obj
            pt.x, pt.y = env.cursor_pos
            return 1

        def _set_capture(hwnd_ptr: Any) -> int:
            prev = env.capture_hwnd or 0
            env.capture_hwnd = _as_int(hwnd_ptr)
            return prev

        def _release_capture() -> int:
            env.capture_hwnd = None
            env.capture_releases += 1
            return 1

        def _create_popup_menu() -> int:
            hmenu = env.next_menu
            env.next_menu += 1
            env.menus_created[hmenu] = []
            return hmenu

        def _append_menu(hmenu_ptr: Any, flags: int, item_id: int, text: str | None) -> int:
            hmenu = _as_int(hmenu_ptr)
            env.menus_created[hmenu].append((int(flags), int(item_id), text))
            return 1

        def _track_popup_menu(
            _hmenu_ptr: Any, _flags: int, _x: int, _y: int, _hwnd: Any, _tpm: Any
        ) -> int:
            return env.menu_return_cmd

        def _destroy_menu(hmenu_ptr: Any) -> int:
            env.menus_destroyed.append(_as_int(hmenu_ptr))
            return 1

        def _set_foreground(hwnd_ptr: Any) -> int:
            env.foreground_calls.append(_as_int(hwnd_ptr))
            return 1

        def _destroy_icon(h: Any) -> int:
            env.destroyed_icons.append(_as_int(h))
            return 1

        def _get_monitor_info(_hmon: Any, mi_ptr: Any) -> int:
            mi = mi_ptr._obj
            left, top, right, bottom = env.work_rect
            mi.rcMonitor.left = left
            mi.rcMonitor.top = top
            mi.rcMonitor.right = right
            mi.rcMonitor.bottom = bottom
            mi.rcWork.left = left
            mi.rcWork.top = top
            mi.rcWork.right = right
            mi.rcWork.bottom = bottom
            return 1

        class _User32:
            MessageBoxW = _StrictWin32Fn("user32.MessageBoxW", lambda *_a: 1)
            LoadImageW = _StrictWin32Fn("user32.LoadImageW", lambda *_a: 0x0000000700010000)
            LoadIconW = _StrictWin32Fn("user32.LoadIconW", lambda *_a: 0x0000000700001111)
            DestroyIcon = _StrictWin32Fn("user32.DestroyIcon", _destroy_icon)
            DefWindowProcW = _StrictWin32Fn("user32.DefWindowProcW", lambda *_a: 0)
            RegisterClassExW = _StrictWin32Fn("user32.RegisterClassExW", _register_class)
            UnregisterClassW = _StrictWin32Fn("user32.UnregisterClassW", _unregister_class)
            CreateWindowExW = _StrictWin32Fn("user32.CreateWindowExW", _create_window)
            DestroyWindow = _StrictWin32Fn("user32.DestroyWindow", _destroy_window)
            ShowWindow = _StrictWin32Fn("user32.ShowWindow", _show_window)
            UpdateWindow = _StrictWin32Fn("user32.UpdateWindow", _update_window)
            SetWindowPos = _StrictWin32Fn("user32.SetWindowPos", _set_window_pos)
            SetWindowRgn = _StrictWin32Fn("user32.SetWindowRgn", _set_window_rgn)
            GetWindowRect = _StrictWin32Fn("user32.GetWindowRect", _get_window_rect)
            IsWindow = _StrictWin32Fn("user32.IsWindow", _is_window)
            IsWindowVisible = _StrictWin32Fn("user32.IsWindowVisible", _is_window_visible)
            IsIconic = _StrictWin32Fn("user32.IsIconic", _is_iconic)
            SetTimer = _StrictWin32Fn("user32.SetTimer", _set_timer)
            KillTimer = _StrictWin32Fn("user32.KillTimer", _kill_timer)
            PostMessageW = _StrictWin32Fn("user32.PostMessageW", _post_message)
            BeginPaint = _StrictWin32Fn("user32.BeginPaint", _begin_paint)
            EndPaint = _StrictWin32Fn("user32.EndPaint", lambda *_a: 1)
            DrawTextW = _StrictWin32Fn("user32.DrawTextW", _draw_text)
            GetCursorPos = _StrictWin32Fn("user32.GetCursorPos", _get_cursor_pos)
            SetCapture = _StrictWin32Fn("user32.SetCapture", _set_capture)
            ReleaseCapture = _StrictWin32Fn("user32.ReleaseCapture", _release_capture)
            CreatePopupMenu = _StrictWin32Fn("user32.CreatePopupMenu", _create_popup_menu)
            AppendMenuW = _StrictWin32Fn("user32.AppendMenuW", _append_menu)
            TrackPopupMenuEx = _StrictWin32Fn("user32.TrackPopupMenuEx", _track_popup_menu)
            DestroyMenu = _StrictWin32Fn("user32.DestroyMenu", _destroy_menu)
            SetForegroundWindow = _StrictWin32Fn("user32.SetForegroundWindow", _set_foreground)
            LoadCursorW = _StrictWin32Fn("user32.LoadCursorW", lambda *_a: 0x0000000800000001)
            MonitorFromWindow = _StrictWin32Fn(
                "user32.MonitorFromWindow", lambda *_a: env.hmon_value
            )
            GetMonitorInfoW = _StrictWin32Fn("user32.GetMonitorInfoW", _get_monitor_info)
            GetSystemMetrics = _StrictWin32Fn("user32.GetSystemMetrics", lambda _idx: 1920)
            GetDpiForWindow = _StrictWin32Fn("user32.GetDpiForWindow", lambda _h: env.dpi)

        return _User32()

    def _build_shell32(self) -> Any:
        env = self

        def _notify(msg: int, nid_ptr: Any) -> int:
            nid = nid_ptr._obj
            env.tray_ops.append((int(msg), str(nid.szTip)))
            return 1

        class _Shell32:
            Shell_NotifyIconW = _StrictWin32Fn("shell32.Shell_NotifyIconW", _notify)

        return _Shell32()

    def _build_dwmapi(self) -> Any:
        env = self

        def _dwm_set(hwnd_ptr: Any, attr: int, val_ptr: Any, _size: int) -> int:
            val = int(val_ptr._obj.value) if hasattr(val_ptr, "_obj") else 0
            env.dwm_calls.append((_as_int(hwnd_ptr), int(attr), val))
            return 0

        class _Dwmapi:
            DwmSetWindowAttribute = _StrictWin32Fn("dwmapi.DwmSetWindowAttribute", _dwm_set)

        return _Dwmapi()

    def send(self, hwnd: int, msg: int, wp: int = 0, lp: int = 0) -> int:
        entry = self.windows[hwnd]
        return int(entry["wndproc"](hwnd, msg, wp, lp))

    def pump_posted(self) -> None:
        while self.posted_messages:
            hwnd, msg, wp, lp = self.posted_messages.pop(0)
            entry = self.windows.get(hwnd)
            if entry is not None:
                entry["wndproc"](hwnd, msg, wp, lp)


def test_pill_creation_styles_ownership_paint_and_region_alignment() -> None:
    """Verify WS_POPUP, non-topmost Origin ownership, SW_SHOWNOACTIVATE, paint, and GDI cleanup."""
    env = _FakePillWin32Env()
    pill = FloatingStatusPill(
        main_hwnd=env.main_hwnd,
        port=47631,
        user32=env.user32,
        gdi32=env.gdi32,
        kernel32=env.kernel32,
        dwmapi=env.dwmapi,
        require_win32=False,
    )
    hwnd = pill.create()
    try:
        meta = env.windows[hwnd]
        assert meta["style"] == FloatingStatusPill.WS_POPUP
        assert meta["ex_style"] == (
            FloatingStatusPill.WS_EX_TOOLWINDOW | FloatingStatusPill.WS_EX_NOACTIVATE
        )
        assert (meta["ex_style"] & WS_EX_TOPMOST) == 0
        assert meta["owner"] == env.main_hwnd
        assert env.show_window_calls == [(hwnd, FloatingStatusPill.SW_SHOWNOACTIVATE)]
        assert pill.visible is True
        assert pill.size == (92, 24)
        assert env.drawn_texts == ["MCP ON"]
        # Rounded region (0, 0, w+1, h+1, h, h) aligns cleanly with RoundRect(0, 0, w, h, h, h)
        assert env.round_rect_calls == [(0, 0, 92, 24, 24, 24)]
        assert len(env.ellipse_calls) == 1
        assert len(env.set_window_rgn_calls) == 1
        assert env.dwm_calls == []
        # Clicking the pill must never activate it
        assert env.send(hwnd, FloatingStatusPill.WM_MOUSEACTIVATE) == pill.MA_NOACTIVATE
        assert env.send(hwnd, FloatingStatusPill.WM_ERASEBKGND) == 1
        assert hwnd in _LIVE_PILL_WNDPROCS
    finally:
        pill.destroy()

    assert pill.hwnd is None
    assert hwnd not in _LIVE_PILL_WNDPROCS
    assert env.registered_classes == {}
    assert env.gdi_live == {}
    assert env.timers_active == set()
    # 5 GDI objects (bg brush, border pen, dot brush, dot pen, font) were created & deleted
    assert len(env.gdi_deleted) == 5


def test_pill_dwm_corner_fallback_when_set_window_rgn_fails() -> None:
    """When SetWindowRgn fails, DeleteObject cleans up HRGN and DWM rounded fallback runs."""
    env = _FakePillWin32Env()
    env.fail_set_window_rgn = True
    pill = FloatingStatusPill(
        main_hwnd=env.main_hwnd,
        port=47631,
        user32=env.user32,
        gdi32=env.gdi32,
        kernel32=env.kernel32,
        dwmapi=env.dwmapi,
        require_win32=False,
    )
    hwnd = pill.create()
    try:
        assert env.dwm_calls == [
            (
                hwnd,
                FloatingStatusPill.DWMWA_WINDOW_CORNER_PREFERENCE,
                FloatingStatusPill.DWMWCP_ROUND,
            )
        ]
        # Failed SetWindowRgn must immediately delete the unowned HRGN
        assert len(env.gdi_deleted) == 1
    finally:
        pill.destroy()
    assert env.gdi_live == {}


def test_pill_dpi_scaling_follow_origin_minimize_hide_and_owner_exit() -> None:
    """Verify 150% DPI scaling, maximized overhang clamping, move tracking, minimize hide & exit."""
    env = _FakePillWin32Env()
    env.dpi = 144  # 150% scaling
    env.main_rect = (-8, -8, 1928, 1048)  # Maximized Origin with 8px frame overhang
    env.work_rect = (0, 0, 1920, 1040)

    pill = FloatingStatusPill(
        main_hwnd=env.main_hwnd,
        port=47631,
        user32=env.user32,
        gdi32=env.gdi32,
        kernel32=env.kernel32,
        require_win32=False,
    )
    hwnd = pill.create()
    try:
        assert pill.size == (138, 36)
        # Maximized anchor uses work_rect right=1920, top=0
        expected_x = 1920 - round((156 + 92) * 1.5)
        expected_y = round(4 * 1.5)
        assert pill.position == (expected_x, expected_y)

        # Restore Origin window to a normal rect and fire WM_TIMER -> pill follows cleanly
        env.main_rect = (200, 120, 1600, 920)
        env.send(hwnd, FloatingStatusPill.WM_TIMER)
        assert pill.position == (1600 - round((156 + 92) * 1.5), 120 + round(4 * 1.5))
        last_swp = env.set_window_pos_calls[-1]
        assert last_swp[3] == 0  # hwndInsertAfter is NULL (never HWND_TOPMOST)
        assert last_swp[4] == (
            FloatingStatusPill.SWP_NOACTIVATE
            | FloatingStatusPill.SWP_NOZORDER
            | FloatingStatusPill.SWP_NOSIZE
        )

        # Minimize Origin -> pill hides
        env.main_iconic = True
        env.send(hwnd, FloatingStatusPill.WM_TIMER)
        assert pill.visible is False
        assert env.show_window_calls[-1] == (hwnd, FloatingStatusPill.SW_HIDE)

        # Restore Origin -> pill re-shows with SW_SHOWNOACTIVATE
        env.main_iconic = False
        env.main_rect = (260, 150, 1660, 950)
        env.send(hwnd, FloatingStatusPill.WM_TIMER)
        assert pill.visible is True
        assert env.show_window_calls[-1] == (hwnd, FloatingStatusPill.SW_SHOWNOACTIVATE)
        assert pill.position == (1660 - round((156 + 92) * 1.5), 150 + round(4 * 1.5))

        # Origin main window closes -> WM_TIMER auto-destroys pill cleanly
        env.main_valid = False
        env.send(hwnd, FloatingStatusPill.WM_TIMER)
        assert pill.hwnd is None
        assert env.registered_classes == {}
        assert env.gdi_live == {}
    finally:
        pill.destroy()


def test_compute_pill_position_clamps_narrow_window_and_offscreen() -> None:
    """Narrow Origin window clamps default pill inside window & visible work area."""
    pos = compute_pill_position(
        (500, 100, 680, 400),
        (0, 0, 1920, 1040),
        pill_w=92,
        pill_h=24,
        offset_x=-248,
        offset_y=4,
        clamp_to_main=True,
        main_margin_px=8,
    )
    assert pos == (508, 104)

    pos_offscreen = compute_pill_position(
        (1850, 1020, 2100, 1300),
        (0, 0, 1920, 1040),
        pill_w=92,
        pill_h=24,
        offset_x=-248,
        offset_y=4,
        clamp_to_main=False,
    )
    assert pos_offscreen == (1828, 1016)


def test_pill_manual_left_drag_updates_offset_and_tracks_origin_move() -> None:
    """Left-drag moves pill without activating, updates relative offset, and persists on move."""
    env = _FakePillWin32Env()
    env.main_rect = (100, 60, 1500, 960)
    pill = FloatingStatusPill(
        main_hwnd=env.main_hwnd,
        port=47631,
        user32=env.user32,
        gdi32=env.gdi32,
        kernel32=env.kernel32,
        require_win32=False,
    )
    hwnd = pill.create()
    try:
        start_x, start_y = pill.position
        assert (start_x, start_y) == (1500 - 248, 64)

        # Start drag
        env.cursor_pos = (start_x + 20, start_y + 10)
        env.send(hwnd, FloatingStatusPill.WM_LBUTTONDOWN)
        assert env.capture_hwnd == hwnd

        # Move pointer by (-100, +40)
        env.cursor_pos = (start_x - 80, start_y + 50)
        env.send(hwnd, FloatingStatusPill.WM_MOUSEMOVE)
        assert pill.position == (start_x - 100, start_y + 40)

        # Timer during active drag does NOT snap pill back
        env.send(hwnd, FloatingStatusPill.WM_TIMER)
        assert pill.position == (start_x - 100, start_y + 40)

        # Release drag
        env.send(hwnd, FloatingStatusPill.WM_LBUTTONUP)
        assert env.capture_hwnd is None
        assert env.capture_releases == 1
        assert pill.offset == ((start_x - 100) - 1500, (start_y + 40) - 60)

        # Move Origin by (+80, +30) -> pill preserves the dragged offset!
        env.main_rect = (180, 90, 1580, 990)
        env.send(hwnd, FloatingStatusPill.WM_TIMER)
        assert pill.position == (start_x - 100 + 80, start_y + 40 + 30)

        # WM_CAPTURECHANGED safely ends drag state if capture is lost externally
        env.send(hwnd, FloatingStatusPill.WM_LBUTTONDOWN)
        assert pill._dragging is True
        env.send(hwnd, FloatingStatusPill.WM_CAPTURECHANGED)
        assert pill._dragging is False
    finally:
        pill.destroy()


def test_pill_right_click_menu_stops_server_and_clears_singleton(tmp_path: Path) -> None:
    """Right-click '停止 Bridge' stops server, removes bridge.json, tray icon, pill & singleton."""
    env = _FakePillWin32Env()
    hs_path = tmp_path / "bridge.json"
    ico_path = tmp_path / "tray.ico"
    ico_path.write_bytes(b"fake-ico")

    class _MinRuntime:
        def get_origin_version(self) -> str:
            return "10.40"

        def get_status(self) -> dict[str, Any]:
            return {"origin_version": "10.40"}

        def run_labtalk(
            self, script: str, *, capture_log: bool = True, read_only: bool = False
        ) -> dict[str, Any]:
            return {"ok": True, "log": "", "elapsed_ms": 0.1, "active_window": ""}

        def eval_str(self, expr: str) -> str:
            return ""

        def eval_float(self, expr: str) -> float:
            return 0.0

    class _FakeDispatcher(ThreadPumpDispatcher):
        hwnd = env.tray_hwnd
        main_hwnd = env.main_hwnd

    ind = BridgeStatusIndicator(
        tray_ico_path=ico_path,
        user32=env.user32,
        shell32=env.shell32,
        gdi32=env.gdi32,
        kernel32=env.kernel32,
        dwmapi=env.dwmapi,
        require_win32=False,
        log_path=tmp_path / "bridge.log",
    )
    server = OriginBridgeServer(
        runtime=_MinRuntime(),
        dispatcher=_FakeDispatcher(tick_interval_s=0.01),
        port=0,
        handshake_path=hs_path,
        status_indicator=ind,
    )
    info = server.start()
    bridge_server._ACTIVE_BRIDGE = server
    try:
        assert ind.pill is not None and ind.pill.hwnd is not None
        pill_hwnd = ind.pill.hwnd
        assert hs_path.is_file()
        assert env.tray_ops == [(0, f"Origin MCP Bridge: Running (port {info['port']})")]

        # Right-click and choose "停止 Bridge"
        env.menu_return_cmd = FloatingStatusPill.CMD_STOP
        env.send(pill_hwnd, FloatingStatusPill.WM_RBUTTONUP)

        # Verify popup menu structure, foreground + WM_NULL dismissal, and DestroyMenu
        assert len(env.menus_created) == 1
        hmenu, items = next(iter(env.menus_created.items()))
        assert items == [
            (
                FloatingStatusPill.MF_STRING
                | FloatingStatusPill.MF_GRAYED
                | FloatingStatusPill.MF_DISABLED,
                FloatingStatusPill.CMD_INFO,
                f"Origin MCP Bridge (端口 {info['port']})",
            ),
            (FloatingStatusPill.MF_SEPARATOR, 0, None),
            (FloatingStatusPill.MF_STRING, FloatingStatusPill.CMD_STOP, "停止 Bridge"),
        ]
        assert env.foreground_calls == [pill_hwnd]
        assert (pill_hwnd, FloatingStatusPill.WM_NULL, 0, 0) in env.posted_messages
        assert env.menus_destroyed == [hmenu]

        # Server, handshake, singleton, tray icon, pill, GDI handles & class all torn down!
        assert not server.is_running
        assert get_active_bridge() is None
        assert not hs_path.exists()
        assert ind.pill is None
        assert env.tray_ops[-1][0] == 2  # NIM_DELETE
        assert env.registered_classes == {}
        assert env.gdi_live == {}
    finally:
        stop_bridge()
        server.stop()


def test_pill_cross_thread_destroy_unique_classes_and_create_failure_cleanup() -> None:
    """Cross-thread destroy posts WM_APP_DESTROY, pins WNDPROC until WM_NCDESTROY, cleans class."""
    env = _FakePillWin32Env()

    # Toggle 1 -> cross-thread destroy (simulating origin_status(stop_bridge=True))
    p1 = FloatingStatusPill(
        main_hwnd=env.main_hwnd,
        port=47631,
        user32=env.user32,
        gdi32=env.gdi32,
        kernel32=env.kernel32,
        require_win32=False,
    )
    h1 = p1.create()
    c1 = p1.class_name
    assert c1 is not None and c1 in env.registered_classes
    assert h1 in _LIVE_PILL_WNDPROCS

    env.current_tid_fn = lambda: env.ui_tid + 55  # background shutdown thread
    t = threading.Thread(target=p1.destroy)
    t.start()
    time.sleep(0.05)
    assert h1 in _LIVE_PILL_WNDPROCS
    assert (h1, FloatingStatusPill.WM_APP_DESTROY, 0, 0) in env.posted_messages

    # Origin UI thread pumps WM_APP_DESTROY -> destroys window & unpins WNDPROC
    env.current_tid_fn = lambda: env.ui_tid
    env.pump_posted()
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert h1 not in _LIVE_PILL_WNDPROCS
    assert c1 not in env.registered_classes
    assert env.gdi_live == {}

    # Toggle 2 -> brand-new unique class name (zero ERROR_CLASS_ALREADY_EXISTS collision)
    p2 = FloatingStatusPill(
        main_hwnd=env.main_hwnd,
        port=47631,
        user32=env.user32,
        gdi32=env.gdi32,
        kernel32=env.kernel32,
        require_win32=False,
    )
    p2.create()
    c2 = p2.class_name
    assert c2 is not None and c2 != c1
    p2.destroy()
    assert env.registered_classes == {}

    # CreateWindowExW failure must immediately release GDI objects and unregister class
    env.fail_create_window = True
    p3 = FloatingStatusPill(
        main_hwnd=env.main_hwnd,
        port=47631,
        user32=env.user32,
        gdi32=env.gdi32,
        kernel32=env.kernel32,
        require_win32=False,
    )
    with pytest.raises(OSError, match="CreateWindowExW"):
        p3.create()
    assert env.registered_classes == {}
    assert env.gdi_live == {}


def test_indicator_graceful_fallback_when_pill_creation_fails(tmp_path: Path) -> None:
    """If pill creation fails, BridgeStatusIndicator logs to bridge.log and keeps tray icon."""
    env = _FakePillWin32Env()
    env.fail_create_window = True
    ico = tmp_path / "tray.ico"
    ico.write_bytes(b"fake-ico")
    log_path = tmp_path / "bridge.log"

    ind = BridgeStatusIndicator(
        tray_ico_path=ico,
        user32=env.user32,
        shell32=env.shell32,
        gdi32=env.gdi32,
        kernel32=env.kernel32,
        require_win32=False,
        log_path=log_path,
    )
    ind.activate(port=47631, tray_hwnd=env.tray_hwnd, main_hwnd=env.main_hwnd)
    assert ind.pill is None
    assert env.tray_ops == [(0, "Origin MCP Bridge: Running (port 47631)")]
    assert "Floating status pill creation failed" in log_path.read_text(encoding="utf-8")

    ind.deactivate()
    assert env.tray_ops[-1][0] == 2  # NIM_DELETE


def test_toggle_bridge_script_starts_fresh_after_stop_via_pill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After stopping via pill (or stale non-running server), next App click starts fresh."""
    apps_dir = tmp_path / "Apps"
    hs_path = tmp_path / "bridge.json"
    res = install_bridge_apps(apps_dir, port=0)
    toggle_path = res.app_dir / "toggle_bridge.py"
    toggle_src = toggle_path.read_text(encoding="utf-8")

    # Verify concise updated startup MessageBoxW mentions draggable MCP ON pill + right-click stop
    assert "MCP ON" in toggle_src
    assert "右键" in toggle_src
    assert "系统托盘" in toggle_src

    # Load the installed toggle_bridge.py in isolation, stubbing origin_mcp_bridge -> real modules
    monkeypatch.setenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", str(hs_path))
    monkeypatch.setenv("ORIGIN_MCP_BRIDGE_PORT", "0")

    dialogs: list[tuple[str, str]] = []
    started_servers: list[OriginBridgeServer] = []

    class _MinRuntime:
        def get_origin_version(self) -> str:
            return "10.40"

        def get_status(self) -> dict[str, Any]:
            return {"origin_version": "10.40"}

        def run_labtalk(
            self, script: str, *, capture_log: bool = True, read_only: bool = False
        ) -> dict[str, Any]:
            return {"ok": True, "log": "", "elapsed_ms": 0.1, "active_window": ""}

        def eval_str(self, expr: str) -> str:
            return ""

        def eval_float(self, expr: str) -> float:
            return 0.0

    def _start_stub(**kwargs: Any) -> dict[str, Any]:
        info = start_bridge(
            port=0,
            handshake_path=kwargs.get("handshake_path"),
            runtime=_MinRuntime(),
            dispatcher=ThreadPumpDispatcher(tick_interval_s=0.01),
            tray_ico_path=kwargs.get("tray_ico_path"),
        )
        active = get_active_bridge()
        assert active is not None
        started_servers.append(active)
        return info

    # Map origin_mcp_bridge.* imports inside toggle_bridge.py cleanly via sys.path/module load
    spec = importlib.util.spec_from_file_location("_test_toggle_bridge_mod", toggle_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)

    # Ensure clean sys.modules isolation for origin_mcp_bridge*
    saved_mods = {
        k: v
        for k, v in sys.modules.items()
        if k == "origin_mcp_bridge" or k.startswith("origin_mcp_bridge.")
    }

    def _record_dialog(title: str, text: str, **_kw: Any) -> bool:
        dialogs.append((title, text))
        return True

    try:
        spec.loader.exec_module(mod)
        monkeypatch.setattr(mod, "_maybe_reload_bridge", lambda: None)
        monkeypatch.setattr(mod, "show_message_box", _record_dialog)
        monkeypatch.setattr(mod, "append_bridge_log", lambda _msg: None)
        monkeypatch.setattr(mod._srv, "get_active_bridge", get_active_bridge)
        monkeypatch.setattr(mod._srv, "stop_bridge", stop_bridge)
        monkeypatch.setattr(mod._srv, "start_bridge", _start_stub)

        # 1. Click Origin App icon -> toggles ON
        mod.main()
        assert len(started_servers) == 1
        srv1 = started_servers[0]
        assert srv1.is_running
        assert get_active_bridge() is srv1
        assert "已启动" in dialogs[-1][1]
        assert "MCP ON" in dialogs[-1][1]

        # 2. User stops bridge via floating pill's right-click "停止 Bridge" callback
        srv1._stop_from_ux()
        assert not srv1.is_running
        assert get_active_bridge() is None
        assert not hs_path.exists()

        # 3. Click Origin App icon again -> MUST start a fresh bridge (NOT say "已停止")!
        mod.main()
        assert len(started_servers) == 2
        srv2 = started_servers[1]
        assert srv2 is not srv1
        assert srv2.is_running
        assert "已启动" in dialogs[-1][1]

        # 4. Even if a stale non-running server were left in _ACTIVE_BRIDGE, next click starts fresh
        srv2.stop()
        bridge_server._ACTIVE_BRIDGE = srv2
        mod.main()
        assert len(started_servers) == 3
        srv3 = started_servers[2]
        assert srv3.is_running
        assert "已启动" in dialogs[-1][1]

        # 5. Normal toggle OFF via App icon stops srv3 cleanly
        mod.main()
        assert not srv3.is_running
        assert get_active_bridge() is None
        assert f"{APP_NAME}" == dialogs[-1][0]
        assert "已停止" in dialogs[-1][1]
    finally:
        stop_bridge()
        for k in list(sys.modules):
            if k == "origin_mcp_bridge" or k.startswith("origin_mcp_bridge."):
                sys.modules.pop(k, None)
        sys.modules.update(saved_mods)
