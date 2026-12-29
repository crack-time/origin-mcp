"""Strict mock-Win32 ctypes tests for Win32MessagePumpDispatcher (C1, C2, C3, H7, M3)."""

from __future__ import annotations

import ctypes
import os
import threading
import time
from typing import Any

import pytest

from origin_mcp.bridge.dispatcher import _LIVE_WNDPROCS, Win32MessagePumpDispatcher
from origin_mcp.bridge.server import OriginBridgeServer


class _StrictWin32Fn:
    """Fake ctypes function asserting ``argtypes`` and ``restype`` are set BEFORE any call."""

    def __init__(self, name: str, impl: Any) -> None:
        self.name = name
        self._impl = impl
        self.argtypes: Any = None
        self.restype: Any = None
        self.call_count = 0

    def __call__(self, *args: Any) -> Any:
        assert self.argtypes is not None, f"{self.name}.argtypes was NOT set before call!"
        assert self.restype is not None, f"{self.name}.restype was NOT set before call!"
        self.call_count += 1
        return self._impl(*args)


class _FakeWin32Env:
    """Simulated 64-bit Windows user32/kernel32 environment with real WNDPROC dispatch."""

    def __init__(self) -> None:
        self.ui_tid = 1001
        self.current_tid_fn: Any = lambda: self.ui_tid
        self.hmodule_64bit = 0x00007FF68A120000
        self.next_hwnd = 0x0000000100020000
        self.main_hwnd = 0x0000000100010000
        self.tool_hwnd = 0x0000000100010001
        self.other_tid_hwnd = 0x0000000100010002
        self.popup_hwnd = 0x0000000100010099

        self.main_window_visible = True
        self.main_window_enabled = True
        self.main_window_valid = True
        self.popup_title = "Save Changes?"

        self.registered_classes: dict[str, Any] = {}
        self.windows: dict[int, tuple[str, Any]] = {}
        self.posted_messages: list[tuple[int, int, int, int]] = []
        self.fail_create_window = False
        self.last_error = 0

        self.kernel32 = self._build_kernel32()
        self.user32 = self._build_user32()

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

    def _build_user32(self) -> Any:
        env = self

        def _register_class(wc_ptr: Any) -> int:
            wc = wc_ptr._obj
            cname = str(wc.lpszClassName)
            if cname in env.registered_classes:
                env.last_error = Win32MessagePumpDispatcher.ERROR_CLASS_ALREADY_EXISTS
                return 0
            env.registered_classes[cname] = wc.lpfnWndProc
            env.last_error = 0
            return 1

        def _unregister_class(cname: str, _hinst: Any) -> int:
            return 1 if env.registered_classes.pop(str(cname), None) is not None else 0

        def _create_window(
            _ex: int,
            cname: str,
            *_rest: Any,
        ) -> int:
            if env.fail_create_window:
                env.last_error = 1400
                return 0
            wndproc = env.registered_classes[str(cname)]
            hwnd = env.next_hwnd
            env.next_hwnd += 1
            env.windows[hwnd] = (str(cname), wndproc)
            return hwnd

        def _as_hwnd_int(val: Any) -> int:
            if isinstance(val, ctypes.c_void_p):
                return int(val.value or 0)
            return int(val or 0)

        def _destroy_window(hwnd_ptr: Any) -> int:
            hwnd = _as_hwnd_int(hwnd_ptr)
            entry = env.windows.pop(hwnd, None)
            if entry is None:
                return 0
            _, wndproc = entry
            wndproc(hwnd, Win32MessagePumpDispatcher.WM_DESTROY, 0, 0)
            wndproc(hwnd, Win32MessagePumpDispatcher.WM_NCDESTROY, 0, 0)
            return 1

        def _enum_windows(cb: Any, lparam: int) -> int:
            candidates = [env.tool_hwnd, env.other_tid_hwnd]
            if env.main_window_visible:
                candidates.append(env.main_hwnd)
            for h in candidates:
                if cb(h, lparam) == 0:
                    break
            return 1

        def _get_wnd_tid_pid(hwnd: Any, pid_ptr: Any) -> int:
            h = _as_hwnd_int(hwnd)
            pid_ptr._obj.value = os.getpid()
            if h == env.other_tid_hwnd:
                return env.ui_tid + 99
            return env.ui_tid

        def _get_window(hwnd: Any, cmd: int) -> int:
            h = _as_hwnd_int(hwnd)
            if cmd == Win32MessagePumpDispatcher.GW_OWNER:
                return 0
            if cmd == Win32MessagePumpDispatcher.GW_ENABLEDPOPUP and h == env.main_hwnd:
                return env.popup_hwnd if not env.main_window_enabled else 0
            return 0

        def _get_window_long(hwnd: Any, idx: int) -> int:
            h = _as_hwnd_int(hwnd)
            if idx == Win32MessagePumpDispatcher.GWL_EXSTYLE and h == env.tool_hwnd:
                return Win32MessagePumpDispatcher.WS_EX_TOOLWINDOW
            return 0

        def _get_window_text(hwnd: Any, buf: Any, _n: int) -> int:
            h = _as_hwnd_int(hwnd)
            if h == env.main_hwnd:
                txt = "OriginPro 2027 - sample.opju"
            elif h == env.popup_hwnd:
                txt = env.popup_title
            else:
                txt = "Apps Gallery"
            buf.value = txt
            return len(txt)

        def _post_message(hwnd_ptr: Any, msg: int, wp: int, lp: int) -> int:
            h = _as_hwnd_int(hwnd_ptr)
            env.posted_messages.append((h, msg, wp, lp))
            return 1

        class _User32:
            DefWindowProcW = _StrictWin32Fn("user32.DefWindowProcW", lambda *_a: 0)
            PostMessageW = _StrictWin32Fn("user32.PostMessageW", _post_message)
            SetTimer = _StrictWin32Fn("user32.SetTimer", lambda *_a: 1)
            KillTimer = _StrictWin32Fn("user32.KillTimer", lambda *_a: 1)
            DestroyWindow = _StrictWin32Fn("user32.DestroyWindow", _destroy_window)
            IsWindow = _StrictWin32Fn(
                "user32.IsWindow",
                lambda h: int(env.main_window_valid) if _as_hwnd_int(h) == env.main_hwnd else 1,
            )
            IsWindowEnabled = _StrictWin32Fn(
                "user32.IsWindowEnabled", lambda _h: int(env.main_window_enabled)
            )
            IsWindowVisible = _StrictWin32Fn("user32.IsWindowVisible", lambda _h: 1)
            GetWindow = _StrictWin32Fn("user32.GetWindow", _get_window)
            GetWindowLongW = _StrictWin32Fn("user32.GetWindowLongW", _get_window_long)
            GetWindowTextW = _StrictWin32Fn("user32.GetWindowTextW", _get_window_text)
            GetWindowThreadProcessId = _StrictWin32Fn(
                "user32.GetWindowThreadProcessId", _get_wnd_tid_pid
            )
            EnumWindows = _StrictWin32Fn("user32.EnumWindows", _enum_windows)
            RegisterClassExW = _StrictWin32Fn("user32.RegisterClassExW", _register_class)
            UnregisterClassW = _StrictWin32Fn("user32.UnregisterClassW", _unregister_class)
            CreateWindowExW = _StrictWin32Fn("user32.CreateWindowExW", _create_window)

        return _User32()

    def pump_all(self) -> None:
        """Deliver all posted messages synchronously on the UI thread."""
        while self.posted_messages:
            hwnd, msg, wp, lp = self.posted_messages.pop(0)
            entry = self.windows.get(hwnd)
            if entry is not None:
                _, wndproc = entry
                wndproc(hwnd, msg, wp, lp)


def test_win32_binds_all_signatures_and_same_thread_submit_fast_path(tmp_path: Any) -> None:
    """C1 + C2 + M3: all Win32 signatures set before use; same-thread start() gets real version."""
    env = _FakeWin32Env()
    disp = Win32MessagePumpDispatcher(
        user32=env.user32,
        kernel32=env.kernel32,
        require_win32=False,
    )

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

    server = OriginBridgeServer(
        runtime=_MinRuntime(),
        dispatcher=disp,
        port=0,
        handshake_path=tmp_path / "bridge.json",
    )
    t0 = time.monotonic()
    info = server.start()
    elapsed = time.monotonic() - t0
    try:
        # C1: No 5-second UI-thread self-deadlock AND real origin_version captured!
        assert elapsed < 1.0
        assert info["origin_version"] == "10.40"
        # M3: Excluded WS_EX_TOOLWINDOW and wrong-thread window; selected Origin main window!
        assert disp.main_hwnd == env.main_hwnd
        assert disp.hwnd is not None and disp.hwnd > 0
        # C2: 64-bit HMODULE preserved without 32-bit truncation.
        assert disp._hinstance == env.hmodule_64bit
    finally:
        server.stop()


def test_win32_start_stop_start_unique_class_and_create_failure_cleanup() -> None:
    """C2: Start -> Stop -> Start uses unique UUID classes and cleans up on CreateWindowExW fail."""
    env = _FakeWin32Env()
    d1 = Win32MessagePumpDispatcher(user32=env.user32, kernel32=env.kernel32, require_win32=False)
    d1.start()
    cname1 = d1._class_name
    assert cname1 is not None and cname1 in env.registered_classes
    d1.stop()
    assert cname1 not in env.registered_classes

    d2 = Win32MessagePumpDispatcher(user32=env.user32, kernel32=env.kernel32, require_win32=False)
    d2.start()
    cname2 = d2._class_name
    assert cname2 is not None and cname2 != cname1
    d2.stop()
    assert cname2 not in env.registered_classes

    # If CreateWindowExW fails, the newly registered class MUST be unregistered immediately.
    env.fail_create_window = True
    d3 = Win32MessagePumpDispatcher(user32=env.user32, kernel32=env.kernel32, require_win32=False)
    with pytest.raises(OSError, match="CreateWindowExW"):
        d3.start()
    assert env.registered_classes == {}


def test_win32_wndproc_pinned_until_wm_ncdestroy_and_exception_contained() -> None:
    """C3: _LIVE_WNDPROCS stays pinned across cross-thread stop timeout until WM_NCDESTROY."""
    env = _FakeWin32Env()
    disp = Win32MessagePumpDispatcher(user32=env.user32, kernel32=env.kernel32, require_win32=False)
    disp.start()
    hwnd = disp._hwnd
    assert hwnd is not None
    assert hwnd in _LIVE_WNDPROCS

    # Verify exception inside _on_ui_tick is caught by _wndproc (never escapes into Win32).
    _, wndproc = env.windows[hwnd]
    orig_tick = disp._on_ui_tick
    disp._on_ui_tick = lambda *, drain: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
    assert wndproc(hwnd, Win32MessagePumpDispatcher.WM_TIMER, 0, 0) == 0
    disp._on_ui_tick = orig_tick  # type: ignore[method-assign]

    # Cross-thread stop posts WM_APP_STOP; while not yet pumped, _LIVE_WNDPROCS MUST keep pin!
    env.current_tid_fn = lambda: 2002  # background thread
    stop_thread = threading.Thread(target=disp.stop)
    stop_thread.start()
    time.sleep(0.05)
    assert hwnd in _LIVE_WNDPROCS

    # Now UI thread pumps WM_APP_STOP -> DestroyWindow -> WM_NCDESTROY -> pin released!
    env.current_tid_fn = lambda: env.ui_tid
    env.pump_all()
    stop_thread.join(timeout=2.0)
    assert not stop_thread.is_alive()
    assert hwnd not in _LIVE_WNDPROCS


def test_win32_cancelled_work_item_never_runs_and_modal_dialog_rediscovery() -> None:
    """H7 + M3: Timed-out queued item is cancelled and skipped; main window lazily rediscovered."""
    env = _FakeWin32Env()
    env.main_window_visible = False  # Hidden at startup -> _main_hwnd is initially None!
    disp = Win32MessagePumpDispatcher(user32=env.user32, kernel32=env.kernel32, require_win32=False)
    disp.start()
    try:
        assert disp._main_hwnd is None

        # Later, main window becomes visible and a modal dialog disables it.
        env.main_window_visible = True
        env.main_window_enabled = False
        env.popup_title = "Origin Warning"
        disp._on_ui_tick(drain=True)
        health = disp.ui_health()
        assert disp._main_hwnd == env.main_hwnd
        assert health.ui_blocked is True
        assert health.modal_dialog_title == "Origin Warning"

        # Background thread submits a mutating task that times out while modal dialog is active.
        ran = False

        def _mutating_task() -> str:
            nonlocal ran
            ran = True
            return "mutated"

        env.current_tid_fn = lambda: 2002
        with pytest.raises(TimeoutError):
            disp.submit(_mutating_task, timeout=0.05)

        # User dismisses modal dialog and UI pumps all queued messages: zombie MUST NOT run!
        env.main_window_enabled = True
        env.current_tid_fn = lambda: env.ui_tid
        env.pump_all()
        assert ran is False
    finally:
        env.current_tid_fn = lambda: env.ui_tid
        disp.stop()
