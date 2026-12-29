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
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

T = TypeVar("T")

# Module-level WNDPROC pin table keyed by HWND integer value.
# Prevents Python GC from freeing a live ctypes WNDPROC thunk while Win32 still
# owns the HWND_MESSAGE window; entries are removed ONLY inside WM_NCDESTROY.
# Preserved across importlib.reload() so live windows never lose GC pins.
_LIVE_WNDPROCS_LOCK: threading.Lock = globals().get("_LIVE_WNDPROCS_LOCK") or threading.Lock()
_existing_wndprocs = globals().get("_LIVE_WNDPROCS")
_LIVE_WNDPROCS: dict[int, tuple[Any, Any]] = (
    _existing_wndprocs if isinstance(_existing_wndprocs, dict) else {}
)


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
    main_window_title: str = ""


class _WorkItem(Generic[T]):
    """Queued UI-thread callable with atomic cancellation and completion signaling."""

    __slots__ = ("_cancelled", "_started", "_state_lock", "done", "error", "fn", "result")

    def __init__(self, fn: Callable[[], T]) -> None:
        self.fn = fn
        self.done = threading.Event()
        self.result: T | None = None
        self.error: BaseException | None = None
        self._state_lock = threading.Lock()
        self._cancelled = False
        self._started = False

    @property
    def cancelled(self) -> bool:
        with self._state_lock:
            return self._cancelled

    def cancel(self) -> bool:
        """Atomically mark this item cancelled if it has not started running yet."""
        with self._state_lock:
            if self._started:
                return False
            self._cancelled = True
            return True

    def run(self) -> None:
        with self._state_lock:
            if self._cancelled:
                self.done.set()
                return
            self._started = True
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

    Supports ``pause()`` / ``resume()`` to deterministically simulate Origin modal-dialog
    UI freezes while the TCP IO thread remains responsive.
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
            if item.cancelled:
                item.done.set()
                continue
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
        # Same-thread fast path avoids self-deadlock if called from the pump thread itself.
        if self._thread is not None and threading.current_thread() is self._thread:
            return fn()
        item: _WorkItem[T] = _WorkItem(fn)
        self._queue.put(item)
        if not item.done.wait(timeout=timeout):
            item.cancel()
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


def _win32_callback_factory() -> Any:
    """Return ``ctypes.WINFUNCTYPE`` on Windows or ``ctypes.CFUNCTYPE`` for unit-test mocks."""
    return getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)


class Win32MessagePumpDispatcher(UiDispatcher):
    """Windows Origin 2027 native UI-thread dispatcher using ``HWND_MESSAGE`` + ``SetTimer``.

    Safety & x64 guarantees:
    - All Win32 API ``argtypes`` / ``restype`` signatures are declared in ``_bind_win32_api``
      BEFORE any Win32 call is issued (prevents 64-bit pointer truncation / OverflowError).
    - Same-thread ``submit()`` executes directly without self-deadlocking Origin's UI thread.
    - ``(self, wndproc_ref)`` is pinned in module-level ``_LIVE_WNDPROCS`` until ``WM_NCDESTROY``
      fires, preventing GC use-after-free crashes if cross-thread ``stop()`` times out.
    - ``_WorkItem.cancel()`` prevents timed-out tasks from executing later as zombie mutations.
    - ``_check_modal_dialog()`` runs before every dequeued item and lazily re-discovers
      Origin's main window if unavailable at startup.
    """

    WM_DESTROY = 0x0002
    WM_ENDSESSION = 0x0016
    WM_NCDESTROY = 0x0082
    WM_TIMER = 0x0113
    WM_APP_WORK = 0x8001
    WM_APP_STOP = 0x8002
    HWND_MESSAGE = ctypes.c_void_p(-3)
    GW_OWNER = 4
    GW_ENABLEDPOPUP = 6
    GWL_EXSTYLE = -20
    WS_EX_TOOLWINDOW = 0x00000080
    ERROR_CLASS_ALREADY_EXISTS = 1410
    TIMER_ID = 0x4F4D  # 'OM'

    def __init__(
        self,
        *,
        watchdog_ms: int = 50,
        user32: Any | None = None,
        kernel32: Any | None = None,
        require_win32: bool = True,
        on_shutdown: Callable[[], None] | None = None,
    ) -> None:
        self._watchdog_ms = watchdog_ms
        self._injected_user32 = user32
        self._injected_kernel32 = kernel32
        self._require_win32 = require_win32
        self._on_shutdown = on_shutdown

        self._queue: queue.Queue[_WorkItem[Any]] = queue.Queue()
        self._lock = threading.Lock()
        self._stopped = False
        self._in_pump = False
        self._ui_busy = False
        self._ui_busy_since: float | None = None
        self._ui_blocked = False
        self._modal_dialog_title: str | None = None
        self._main_window_title: str = ""
        self._last_tick = time.monotonic()

        self._hwnd: int | None = None
        self._hinstance: int | None = None
        self._main_hwnd: int | None = None
        self._class_name: str | None = None
        self._ui_thread_id: int | None = None
        self._wndproc_ref: Any = None
        self._wndproc_type: Any = None
        self._enum_proc_type: Any = None
        self._wndclass_struct: Any = None
        self._timer_id: int | None = None
        self._destroy_done = threading.Event()
        self._user32: Any = None
        self._kernel32: Any = None

    @property
    def hwnd(self) -> int | None:
        """Return the hidden message-only window handle used for UI dispatch."""
        with self._lock:
            return self._hwnd

    @property
    def main_hwnd(self) -> int | None:
        """Return Origin's top-level main window handle (lazily re-discovering if needed)."""
        if self._main_hwnd is None and self._user32 is not None:
            self._main_hwnd = self._find_origin_main_window()
        return self._main_hwnd

    def set_on_shutdown(self, callback: Callable[[], None] | None) -> None:
        """Register an optional shutdown callback invoked on Windows ``WM_ENDSESSION``."""
        with self._lock:
            self._on_shutdown = callback

    def _bind_win32_api(self, user32: Any, kernel32: Any) -> None:
        """Declare exact x64-safe ``argtypes`` and ``restype`` for every Win32 API used."""
        cb_factory = _win32_callback_factory()
        lresult = ctypes.c_ssize_t
        wparam = ctypes.c_size_t
        lparam = ctypes.c_ssize_t
        hwnd_t = ctypes.c_void_p
        uint_t = ctypes.c_uint
        dword_t = ctypes.c_uint32

        wndproc_type = cb_factory(lresult, hwnd_t, uint_t, wparam, lparam)
        enum_proc_type = cb_factory(ctypes.c_int, hwnd_t, lparam)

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

        self._wndproc_type = wndproc_type
        self._enum_proc_type = enum_proc_type
        self._wndclass_struct = WNDCLASSEXW

        # kernel32 bindings
        kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        kernel32.GetModuleHandleW.restype = ctypes.c_void_p
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = dword_t

        # user32 bindings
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
        user32.IsWindow.argtypes = [hwnd_t]
        user32.IsWindow.restype = ctypes.c_int
        user32.IsWindowEnabled.argtypes = [hwnd_t]
        user32.IsWindowEnabled.restype = ctypes.c_int
        user32.IsWindowVisible.argtypes = [hwnd_t]
        user32.IsWindowVisible.restype = ctypes.c_int
        user32.GetWindow.argtypes = [hwnd_t, uint_t]
        user32.GetWindow.restype = hwnd_t
        user32.GetWindowLongW.argtypes = [hwnd_t, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.GetWindowTextW.argtypes = [hwnd_t, ctypes.c_wchar_p, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [hwnd_t, ctypes.POINTER(dword_t)]
        user32.GetWindowThreadProcessId.restype = dword_t
        user32.EnumWindows.argtypes = [enum_proc_type, lparam]
        user32.EnumWindows.restype = ctypes.c_int
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = ctypes.c_ushort
        user32.UnregisterClassW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
        user32.UnregisterClassW.restype = ctypes.c_int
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

    def start(self) -> None:
        if self._require_win32 and sys.platform != "win32":
            raise RuntimeError("Win32MessagePumpDispatcher requires Windows (win32).")

        if self._injected_user32 is not None and self._injected_kernel32 is not None:
            user32 = self._injected_user32
            kernel32 = self._injected_kernel32
        elif sys.platform == "win32":
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        else:
            raise RuntimeError("Win32MessagePumpDispatcher requires Windows (win32).")

        # Bind EVERY Win32 API signature BEFORE issuing any Win32 call!
        self._bind_win32_api(user32, kernel32)
        self._user32 = user32
        self._kernel32 = kernel32

        self._ui_thread_id = int(kernel32.GetCurrentThreadId())
        self._main_hwnd = self._find_origin_main_window()
        self._refresh_main_window_title()

        def _wndproc(hwnd: Any, msg: int, wp: int, lp: int) -> int:
            try:
                if msg == self.WM_APP_WORK:
                    self._on_ui_tick(drain=True)
                    return 0
                if msg == self.WM_TIMER:
                    self._on_ui_tick(drain=True)
                    return 0
                if msg == self.WM_APP_STOP:
                    self._teardown_on_ui_thread()
                    return 0
                if msg == self.WM_ENDSESSION:
                    # NOTE: HWND_MESSAGE windows do not receive broadcast WM_ENDSESSION on real
                    # Windows (top-level FloatingStatusPill handles OS shutdown/logoff); keep this
                    # handler only as a defensive fallback / direct-dispatch hook.
                    if wp:
                        with self._lock:
                            cb = self._on_shutdown
                        if cb is not None:
                            with contextlib.suppress(Exception):
                                cb()
                    return 0
                if msg == self.WM_NCDESTROY:
                    hwnd_key = int(hwnd) if hwnd else None
                    if hwnd_key is not None:
                        with _LIVE_WNDPROCS_LOCK:
                            _LIVE_WNDPROCS.pop(hwnd_key, None)
                    return int(user32.DefWindowProcW(hwnd, msg, wp, lp))
            except Exception:
                return int(user32.DefWindowProcW(hwnd, msg, wp, lp))
            return int(user32.DefWindowProcW(hwnd, msg, wp, lp))

        self._wndproc_ref = self._wndproc_type(_wndproc)
        hinstance = kernel32.GetModuleHandleW(None)
        self._hinstance = int(hinstance) if hinstance else None
        class_name = f"OriginMCPBridgePump_{os.getpid()}_{uuid.uuid4().hex}"

        wc = self._wndclass_struct()
        wc.cbSize = ctypes.sizeof(self._wndclass_struct)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = ctypes.c_void_p(self._hinstance)
        wc.lpszClassName = class_name

        atom = user32.RegisterClassExW(ctypes.byref(wc))
        last_err = self._get_last_error()
        if not atom and last_err != self.ERROR_CLASS_ALREADY_EXISTS:
            raise OSError(f"RegisterClassExW failed with error {last_err}.")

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
            ctypes.c_void_p(self._hinstance),
            None,
        )
        if not hwnd:
            create_err = self._get_last_error()
            with contextlib.suppress(Exception):
                user32.UnregisterClassW(class_name, ctypes.c_void_p(self._hinstance))
            raise OSError(f"CreateWindowExW(HWND_MESSAGE) failed with error {create_err}.")

        hwnd_int = int(hwnd)
        with _LIVE_WNDPROCS_LOCK:
            _LIVE_WNDPROCS[hwnd_int] = (self, self._wndproc_ref)

        with self._lock:
            self._class_name = class_name
            self._hwnd = hwnd_int
            self._stopped = False
            self._last_tick = time.monotonic()
        self._destroy_done.clear()

        timer_id = user32.SetTimer(
            ctypes.c_void_p(hwnd_int), self.TIMER_ID, self._watchdog_ms, None
        )
        self._timer_id = int(timer_id) if timer_id else None

    def _get_last_error(self) -> int:
        get_err = getattr(ctypes, "get_last_error", None)
        return int(get_err()) if callable(get_err) else 0

    def _find_origin_main_window(self) -> int | None:
        """Locate Origin's main visible top-level window on the UI thread."""
        if self._user32 is None or self._enum_proc_type is None:
            return None
        user32 = self._user32
        pid = os.getpid()
        preferred: list[int] = []
        fallback: list[int] = []

        def _enum_cb(hwnd: Any, _lparam: int) -> int:
            win_pid = ctypes.c_uint32(0)
            tid = int(user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid)))
            if win_pid.value != pid:
                return 1
            if self._ui_thread_id is not None and tid != self._ui_thread_id:
                return 1
            if not user32.IsWindowVisible(hwnd):
                return 1
            owner = user32.GetWindow(hwnd, self.GW_OWNER)
            if owner:
                return 1
            ex_style = int(user32.GetWindowLongW(hwnd, self.GWL_EXSTYLE))
            if ex_style & self.WS_EX_TOOLWINDOW:
                return 1
            buf = ctypes.create_unicode_buffer(256)
            nchars = int(user32.GetWindowTextW(hwnd, buf, 256))
            title = buf.value if nchars > 0 else ""
            if "origin" in title.lower():
                preferred.append(int(hwnd))
            else:
                fallback.append(int(hwnd))
            return 1

        cb = self._enum_proc_type(_enum_cb)
        user32.EnumWindows(cb, 0)
        if preferred:
            return preferred[0]
        return fallback[0] if fallback else None

    def _check_modal_dialog(self) -> tuple[bool, str | None]:
        """Return ``(is_blocked, dialog_title)`` if Origin's main window is disabled by a modal."""
        if self._user32 is None:
            return False, None
        if self._main_hwnd is None or not self._user32.IsWindow(ctypes.c_void_p(self._main_hwnd)):
            self._main_hwnd = self._find_origin_main_window()
        if self._main_hwnd is None:
            return False, None
        main_ptr = ctypes.c_void_p(self._main_hwnd)
        enabled = bool(self._user32.IsWindowEnabled(main_ptr))
        if enabled:
            return False, None
        popup = self._user32.GetWindow(main_ptr, self.GW_ENABLEDPOPUP)
        title: str | None = None
        if popup and int(popup) != self._main_hwnd:
            buf = ctypes.create_unicode_buffer(256)
            nchars = int(self._user32.GetWindowTextW(popup, buf, 256))
            if nchars > 0:
                title = buf.value
        return True, title or "Modal dialog active"

    def _refresh_main_window_title(self) -> str:
        """Read Origin's main window title on the UI thread for lock-free heartbeat snapshots."""
        if self._user32 is None or self._main_hwnd is None:
            return self._main_window_title
        if not self._user32.IsWindow(ctypes.c_void_p(self._main_hwnd)):
            return self._main_window_title
        buf = ctypes.create_unicode_buffer(512)
        nchars = int(self._user32.GetWindowTextW(ctypes.c_void_p(self._main_hwnd), buf, 512))
        title = buf.value if nchars > 0 else ""
        with self._lock:
            self._main_window_title = title
        return title

    def _on_ui_tick(self, *, drain: bool) -> None:
        now = time.monotonic()
        blocked, dialog_title = self._check_modal_dialog()
        self._refresh_main_window_title()
        with self._lock:
            self._last_tick = now
            self._ui_blocked = blocked
            self._modal_dialog_title = dialog_title
            stopped = self._stopped
        if not drain or blocked or self._in_pump or stopped:
            return
        self._in_pump = True
        try:
            while True:
                with self._lock:
                    if self._stopped:
                        break
                # Re-check modal dialog state before EVERY queued item.
                blocked_now, dialog_now = self._check_modal_dialog()
                with self._lock:
                    self._ui_blocked = blocked_now
                    self._modal_dialog_title = dialog_now
                if blocked_now:
                    break
                try:
                    item = self._queue.get_nowait()
                except queue.Empty:
                    break
                if item.cancelled:
                    item.done.set()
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
        finally:
            self._in_pump = False

    def _teardown_on_ui_thread(self) -> None:
        with self._lock:
            hwnd = self._hwnd
            self._hwnd = None
            class_name = self._class_name
            self._class_name = None
            timer_id = self._timer_id
            self._timer_id = None
            hinstance = self._hinstance

        if self._user32 is not None and hwnd is not None:
            hwnd_ptr = ctypes.c_void_p(hwnd)
            if timer_id is not None:
                with contextlib.suppress(Exception):
                    self._user32.KillTimer(hwnd_ptr, timer_id)
            with contextlib.suppress(Exception):
                self._user32.DestroyWindow(hwnd_ptr)
        if self._user32 is not None and class_name:
            with contextlib.suppress(Exception):
                self._user32.UnregisterClassW(class_name, ctypes.c_void_p(hinstance))
        self._destroy_done.set()

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            hwnd = self._hwnd

        if hwnd is not None and self._user32 is not None and self._kernel32 is not None:
            with contextlib.suppress(Exception):
                curr_tid = int(self._kernel32.GetCurrentThreadId())
                if curr_tid == self._ui_thread_id:
                    self._teardown_on_ui_thread()
                else:
                    self._user32.PostMessageW(ctypes.c_void_p(hwnd), self.WM_APP_STOP, 0, 0)
                    self._destroy_done.wait(timeout=2.0)

        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                break
            item.cancel()
            item.error = RuntimeError("Origin bridge dispatcher stopped before task ran.")
            item.done.set()

    def submit(self, fn: Callable[[], T], *, timeout: float) -> T:
        with self._lock:
            stopped = self._stopped
            hwnd = self._hwnd
        if stopped or hwnd is None:
            raise RuntimeError("Win32MessagePumpDispatcher is not running.")

        # Same-thread fast path prevents UI-thread self-deadlock (e.g. during startup).
        if self._kernel32 is not None:
            curr_tid = int(self._kernel32.GetCurrentThreadId())
            if curr_tid == self._ui_thread_id:
                if self._in_pump:
                    raise RuntimeError("Re-entrant submit() on Origin UI thread is not allowed.")
                return fn()

        item: _WorkItem[T] = _WorkItem(fn)
        self._queue.put(item)
        if self._user32 is not None:
            self._user32.PostMessageW(ctypes.c_void_p(hwnd), self.WM_APP_WORK, 0, 0)
        if not item.done.wait(timeout=timeout):
            item.cancel()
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
                main_window_title=self._main_window_title,
            )


def create_default_dispatcher() -> UiDispatcher:
    """Create the appropriate UI-thread dispatcher for the current platform."""
    if sys.platform == "win32":
        return Win32MessagePumpDispatcher()
    return ThreadPumpDispatcher()
