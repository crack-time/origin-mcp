"""UI-thread dispatchers for Origin 2027 (Win32 HWND_MESSAGE + SetTimer, plus portable test pump).

Pure Python standard library (``ctypes``, ``queue``, ``threading``).
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import queue
import sys
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

T = TypeVar("T")


@dataclass(frozen=True)
class UiHealthSnapshot:
    """Lock-free snapshot readable from the IO thread for instant ``heartbeat`` responses."""

    dispatcher_kind: str
    queue_depth: int
    ui_busy: bool
    ui_busy_duration_s: float
    ui_blocked: bool
    modal_dialog_title: str | None
    last_ui_tick_age_s: float


class _WorkItem(Generic[T]):
    """Queued UI-thread callable with synchronous completion event."""

    __slots__ = ("done", "error", "fn", "result")

    def __init__(self, fn: Callable[[], T]) -> None:
        self.fn = fn
        self.done = threading.Event()
        self.result: T | None = None
        self.error: BaseException | None = None

    def run(self) -> None:
        try:
            self.result = self.fn()
        except BaseException as exc:
            self.error = exc
        finally:
            self.done.set()


class UiDispatcher(ABC):
    """Abstract UI-thread task pump guaranteeing serialized Origin API execution."""

    @abstractmethod
    def start(self) -> None:
        """Register the UI-thread message/timer pump (must be called on the UI thread)."""

    @abstractmethod
    def stop(self) -> None:
        """Unregister the UI-thread pump and fail any remaining queued work."""

    @abstractmethod
    def submit(self, fn: Callable[[], T], *, timeout: float) -> T:
        """Enqueue *fn* to execute on the UI thread and block the caller up to *timeout* s."""

    @abstractmethod
    def ui_health(self) -> UiHealthSnapshot:
        """Return a non-blocking health snapshot safe to call from the TCP IO thread."""


class ThreadPumpDispatcher(UiDispatcher):
    """Portable single-thread UI pump for unit tests and non-Windows environments.

    Supports ``pause()`` / ``resume()`` and ``set_modal_dialog()`` to deterministically
    simulate Origin modal-dialog UI freezes while the TCP IO thread remains responsive.
    """

    def __init__(self, *, tick_interval_s: float = 0.02) -> None:
        self._tick_interval_s = tick_interval_s
        self._queue: queue.Queue[_WorkItem[Any] | None] = queue.Queue()
        self._stop_event = threading.Event()
        self._unpaused_event = threading.Event()
        self._unpaused_event.set()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._ui_busy = False
        self._ui_busy_since: float | None = None
        self._ui_blocked = False
        self._modal_dialog_title: str | None = None
        self._last_tick = time.monotonic()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._last_tick = time.monotonic()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="origin-mcp-ui-pump",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._unpaused_event.set()
        self._queue.put(None)
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)
        self._drain_cancelled()

    def pause(self, *, modal_dialog_title: str | None = "Modal Dialog") -> None:
        """Simulate a modal dialog blocking the UI thread."""
        with self._lock:
            self._ui_blocked = True
            self._modal_dialog_title = modal_dialog_title
        self._unpaused_event.clear()

    def resume(self) -> None:
        """Release a simulated modal dialog block."""
        with self._lock:
            self._ui_blocked = False
            self._modal_dialog_title = None
            self._last_tick = time.monotonic()
        self._unpaused_event.set()

    def _drain_cancelled(self) -> None:
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            if item is not None:
                item.error = RuntimeError("Origin bridge dispatcher stopped before task ran.")
                item.done.set()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            if not self._unpaused_event.is_set():
                self._unpaused_event.wait(timeout=self._tick_interval_s)
                continue
            with self._lock:
                self._last_tick = time.monotonic()
            try:
                item = self._queue.get(timeout=self._tick_interval_s)
            except queue.Empty:
                continue
            if item is None:
                break
            # Re-check pause state right before executing (simulates modal dialog appearing).
            if not self._unpaused_event.is_set():
                self._queue.put(item)
                continue
            with self._lock:
                self._ui_busy = True
                self._ui_busy_since = time.monotonic()
            try:
                item.run()
            finally:
                with self._lock:
                    self._ui_busy = False
                    self._ui_busy_since = None
                    self._last_tick = time.monotonic()

    def submit(self, fn: Callable[[], T], *, timeout: float) -> T:
        if self._stop_event.is_set():
            raise RuntimeError("Origin bridge dispatcher is stopped.")
        item: _WorkItem[T] = _WorkItem(fn)
        self._queue.put(item)
        if not item.done.wait(timeout=timeout):
            raise TimeoutError(f"UI-thread execution timed out after {timeout:.2f}s.")
        if item.error is not None:
            raise item.error
        return item.result  # type: ignore[return-value]

    def ui_health(self) -> UiHealthSnapshot:
        now = time.monotonic()
        with self._lock:
            busy_dur = (
                (now - self._ui_busy_since) if (self._ui_busy and self._ui_busy_since) else 0.0
            )
            tick_age = max(0.0, now - self._last_tick)
            return UiHealthSnapshot(
                dispatcher_kind="thread_pump",
                queue_depth=self._queue.qsize(),
                ui_busy=self._ui_busy,
                ui_busy_duration_s=round(busy_dur, 3),
                ui_blocked=self._ui_blocked,
                modal_dialog_title=self._modal_dialog_title,
                last_ui_tick_age_s=round(tick_age, 3),
            )


class Win32MessagePumpDispatcher(UiDispatcher):
    """Windows Origin 2027 native UI-thread dispatcher using ``HWND_MESSAGE`` + ``SetTimer``.

    Architecture:
    - ``start()`` MUST be called on Origin's main Win32 UI thread (e.g. from ``Launch.ogs``).
    - Creates a hidden message-only window (``HWND_MESSAGE``) owned by Origin's UI thread
      plus a 50 ms ``SetTimer`` watchdog.
    - Background TCP threads enqueue work into ``self._queue`` and immediately invoke
      ``PostMessageW(hwnd, WM_APP_WORK, 0, 0)`` for sub-millisecond wakeup on the UI thread.
    - Before running any Origin API call, the UI callback verifies:
      1. Re-entrancy guard (``self._in_pump``) is clear so LabTalk commands that pump
         messages internally cannot trigger nested execution.
      2. Origin's main window is still enabled (``IsWindowEnabled(main_hwnd)``). When a
         modal dialog disables Origin's main window, the pump does NOT re-enter ``PyOrigin``
         and records ``ui_blocked=True`` plus the active popup dialog title for immediate
         reporting via the IO-thread ``heartbeat`` RPC.
    - ``stop()`` kills the timer and destroys the hidden window cleanly on the UI thread,
      leaving zero lingering hooks when closing Origin.
    """

    WM_TIMER = 0x0113
    WM_DESTROY = 0x0002
    WM_APP_WORK = 0x8001
    WM_APP_STOP = 0x8002
    HWND_MESSAGE = ctypes.c_void_p(-3)
    GW_ENABLEDPOPUP = 6
    TIMER_ID = 0x4F4D  # 'OM'

    def __init__(self, *, watchdog_ms: int = 50) -> None:
        self._watchdog_ms = watchdog_ms
        self._queue: queue.Queue[_WorkItem[Any]] = queue.Queue()
        self._lock = threading.Lock()
        self._stopped = False
        self._in_pump = False
        self._ui_busy = False
        self._ui_busy_since: float | None = None
        self._ui_blocked = False
        self._modal_dialog_title: str | None = None
        self._last_tick = time.monotonic()

        self._hwnd: int | None = None
        self._main_hwnd: int | None = None
        self._class_name: str | None = None
        self._ui_thread_id: int | None = None
        self._wndproc_ref: Any = None
        self._timer_id: int | None = None
        self._destroy_done = threading.Event()
        self._user32: Any = None
        self._kernel32: Any = None

    def start(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Win32MessagePumpDispatcher requires Windows (win32).")

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._user32 = user32
        self._kernel32 = kernel32

        self._ui_thread_id = int(kernel32.GetCurrentThreadId())
        self._main_hwnd = self._find_origin_main_window()

        lresult = ctypes.c_ssize_t
        wparam = ctypes.c_size_t
        lparam = ctypes.c_ssize_t
        hwnd_t = ctypes.c_void_p
        uint_t = ctypes.c_uint

        wndproc_type = ctypes.WINFUNCTYPE(lresult, hwnd_t, uint_t, wparam, lparam)

        user32.DefWindowProcW.argtypes = [hwnd_t, uint_t, wparam, lparam]
        user32.DefWindowProcW.restype = lresult
        user32.PostMessageW.argtypes = [hwnd_t, uint_t, wparam, lparam]
        user32.PostMessageW.restype = ctypes.c_int
        user32.SetTimer.argtypes = [hwnd_t, ctypes.c_size_t, uint_t, ctypes.c_void_p]
        user32.SetTimer.restype = ctypes.c_size_t
        user32.KillTimer.argtypes = [hwnd_t, ctypes.c_size_t]
        user32.KillTimer.restype = ctypes.c_int
        user32.DestroyWindow.argtypes = [hwnd_t]
        user32.DestroyWindow.restype = ctypes.c_int
        user32.IsWindowEnabled.argtypes = [hwnd_t]
        user32.IsWindowEnabled.restype = ctypes.c_int
        user32.GetWindow.argtypes = [hwnd_t, uint_t]
        user32.GetWindow.restype = hwnd_t
        user32.GetWindowTextW.argtypes = [hwnd_t, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.c_uint),
                ("style", ctypes.c_uint),
                ("lpfnWndProc", wndproc_type),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", ctypes.c_void_p),
                ("hIcon", ctypes.c_void_p),
                ("hCursor", ctypes.c_void_p),
                ("hbrBackground", ctypes.c_void_p),
                ("lpszMenuName", ctypes.c_wchar_p),
                ("lpszClassName", ctypes.c_wchar_p),
                ("hIconSm", ctypes.c_void_p),
            ]

        def _wndproc(hwnd: Any, msg: int, wp: int, lp: int) -> int:
            if msg == self.WM_APP_WORK:
                self._on_ui_tick(drain=True)
                return 0
            if msg == self.WM_TIMER:
                self._on_ui_tick(drain=True)
                return 0
            if msg == self.WM_APP_STOP:
                self._teardown_on_ui_thread()
                return 0
            if msg == self.WM_DESTROY:
                self._destroy_done.set()
                return 0
            return int(user32.DefWindowProcW(hwnd, msg, wp, lp))

        self._wndproc_ref = wndproc_type(_wndproc)
        hinstance = kernel32.GetModuleHandleW(None)
        class_name = f"OriginMCPBridgePump_{os.getpid()}_{id(self)}"
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinstance
        wc.lpszClassName = class_name

        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = ctypes.c_ushort
        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            raise OSError(f"RegisterClassExW failed with error {ctypes.get_last_error()}.")

        user32.CreateWindowExW.argtypes = [
            ctypes.c_uint,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            hwnd_t,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        user32.CreateWindowExW.restype = hwnd_t
        hwnd = user32.CreateWindowExW(
            0,
            class_name,
            "OriginMCPBridgeMessageWindow",
            0,
            0,
            0,
            0,
            0,
            self.HWND_MESSAGE,
            None,
            hinstance,
            None,
        )
        if not hwnd:
            raise OSError(f"CreateWindowExW(HWND_MESSAGE) failed: {ctypes.get_last_error()}.")

        self._class_name = class_name
        self._hwnd = int(hwnd)
        self._stopped = False
        self._destroy_done.clear()
        self._last_tick = time.monotonic()

        timer_id = user32.SetTimer(hwnd, self.TIMER_ID, self._watchdog_ms, None)
        self._timer_id = int(timer_id) if timer_id else None

    def _find_origin_main_window(self) -> int | None:
        """Locate the main visible top-level window belonging to the current Origin process."""
        if sys.platform != "win32" or self._user32 is None:
            return None
        user32 = self._user32
        pid = os.getpid()
        found: list[int] = []

        enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_ssize_t)

        def _enum_cb(hwnd: Any, _lparam: int) -> int:
            win_pid = ctypes.c_uint(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if win_pid.value == pid and user32.IsWindowVisible(hwnd):
                owner = user32.GetWindow(hwnd, 4)  # GW_OWNER
                if not owner:
                    found.append(int(hwnd))
                    return 0
            return 1

        cb = enum_proc_type(_enum_cb)
        user32.EnumWindows(cb, 0)
        return found[0] if found else None

    def _check_modal_dialog(self) -> tuple[bool, str | None]:
        """Return ``(is_blocked, dialog_title)`` if Origin's main window is disabled by a modal."""
        if self._user32 is None or self._main_hwnd is None:
            return False, None
        enabled = bool(self._user32.IsWindowEnabled(ctypes.c_void_p(self._main_hwnd)))
        if enabled:
            return False, None
        popup = self._user32.GetWindow(ctypes.c_void_p(self._main_hwnd), self.GW_ENABLEDPOPUP)
        title: str | None = None
        if popup and int(popup) != self._main_hwnd:
            buf = ctypes.create_unicode_buffer(256)
            nchars = self._user32.GetWindowTextW(popup, buf, 256)
            if nchars > 0:
                title = buf.value
        return True, title or "Modal dialog active"

    def _on_ui_tick(self, *, drain: bool) -> None:
        now = time.monotonic()
        blocked, dialog_title = self._check_modal_dialog()
        with self._lock:
            self._last_tick = now
            self._ui_blocked = blocked
            self._modal_dialog_title = dialog_title
        if not drain or blocked or self._in_pump or self._stopped:
            return
        self._in_pump = True
        try:
            while not self._stopped:
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                with self._lock:
                    self._ui_busy = True
                    self._ui_busy_since = time.monotonic()
                try:
                    item.run()
                finally:
                    with self._lock:
                        self._ui_busy = False
                        self._ui_busy_since = None
                        self._last_tick = time.monotonic()
        finally:
            self._in_pump = False

    def _teardown_on_ui_thread(self) -> None:
        if self._user32 is not None and self._hwnd is not None:
            hwnd_ptr = ctypes.c_void_p(self._hwnd)
            if self._timer_id is not None:
                self._user32.KillTimer(hwnd_ptr, self._timer_id)
                self._timer_id = None
            self._user32.DestroyWindow(hwnd_ptr)
            self._hwnd = None
        if self._user32 is not None and self._kernel32 is not None and self._class_name:
            with contextlib.suppress(Exception):
                self._user32.UnregisterClassW(
                    self._class_name,
                    self._kernel32.GetModuleHandleW(None),
                )
            self._class_name = None
        self._destroy_done.set()

    def stop(self) -> None:
        self._stopped = True
        if self._hwnd is not None and self._user32 is not None and self._kernel32 is not None:
            curr_tid = int(self._kernel32.GetCurrentThreadId())
            if curr_tid == self._ui_thread_id:
                self._teardown_on_ui_thread()
            else:
                self._user32.PostMessageW(ctypes.c_void_p(self._hwnd), self.WM_APP_STOP, 0, 0)
                self._destroy_done.wait(timeout=2.0)
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            item.error = RuntimeError("Origin bridge dispatcher stopped before task ran.")
            item.done.set()

    def submit(self, fn: Callable[[], T], *, timeout: float) -> T:
        if self._stopped or self._hwnd is None:
            raise RuntimeError("Win32MessagePumpDispatcher is not running.")
        item: _WorkItem[T] = _WorkItem(fn)
        self._queue.put(item)
        if self._user32 is not None:
            self._user32.PostMessageW(ctypes.c_void_p(self._hwnd), self.WM_APP_WORK, 0, 0)
        if not item.done.wait(timeout=timeout):
            raise TimeoutError(f"Origin UI-thread dispatch timed out after {timeout:.2f}s.")
        if item.error is not None:
            raise item.error
        return item.result  # type: ignore[return-value]

    def ui_health(self) -> UiHealthSnapshot:
        now = time.monotonic()
        with self._lock:
            busy_dur = (
                (now - self._ui_busy_since) if (self._ui_busy and self._ui_busy_since) else 0.0
            )
            tick_age = max(0.0, now - self._last_tick)
            return UiHealthSnapshot(
                dispatcher_kind="win32_hwnd_message",
                queue_depth=self._queue.qsize(),
                ui_busy=self._ui_busy,
                ui_busy_duration_s=round(busy_dur, 3),
                ui_blocked=self._ui_blocked,
                modal_dialog_title=self._modal_dialog_title,
                last_ui_tick_age_s=round(tick_age, 3),
            )


def create_default_dispatcher() -> UiDispatcher:
    """Create the appropriate UI-thread dispatcher for the current platform."""
    if sys.platform == "win32":
        return Win32MessagePumpDispatcher()
    return ThreadPumpDispatcher()
