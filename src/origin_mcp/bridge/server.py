"""Two-thread TCP bridge server running inside Windows Origin 2027's embedded Python.

Pure Python standard library + ``originpro`` (zero third-party dependencies).
- IO thread: accepts TCP connections on ``127.0.0.1``, validates length-prefixed JSON
  frames + constant-time 256-bit Bearer token, and answers ``heartbeat`` IMMEDIATELY
  without touching the UI queue.
- UI thread: executes all Origin/LabTalk work serially through ``UiDispatcher``.
- Graceful ``stop_bridge``: clears active singleton immediately, sends ACK first, then
  tears down the UI timer/window, listening socket, IO thread, and ``bridge.json``.
"""

from __future__ import annotations

import atexit
import contextlib
import ntpath
import os
import socket
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from origin_mcp.bridge.dispatcher import UiDispatcher, create_default_dispatcher
from origin_mcp.bridge.runtime import EmbeddedOriginRuntime, OriginRuntime
from origin_mcp.bridge.ux import (
    BridgeStatusIndicator,
    append_bridge_log,
    format_project_display_name,
)
from origin_mcp.bridge.wire import (
    BRIDGE_VERSION,
    DEFAULT_BRIDGE_HOST,
    DEFAULT_BRIDGE_PORT,
    PROTOCOL_VERSION,
    WireError,
    default_bridge_instance_path,
    generate_token,
    recv_frame,
    remove_handshake_if_owned,
    send_frame,
    validate_bridge_port,
    verify_token,
    write_handshake_atomic,
)

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_BRIDGE: OriginBridgeServer | None = None
_AUTO_START_CLAIMED = bool(globals().get("_AUTO_START_CLAIMED", False))
_MAX_CONCURRENT_CONNS = 32


class OriginBridgeServer:
    """Authenticated loopback TCP bridge with decoupled IO heartbeat and UI execution."""

    def __init__(
        self,
        *,
        runtime: OriginRuntime | None = None,
        dispatcher: UiDispatcher | None = None,
        host: str = DEFAULT_BRIDGE_HOST,
        port: int = DEFAULT_BRIDGE_PORT,
        handshake_path: Path | None = None,
        token: str | None = None,
        pid: int | None = None,
        ui_timeout_s: float = 30.0,
        max_connections: int = _MAX_CONCURRENT_CONNS,
        status_indicator: BridgeStatusIndicator | None = None,
        automatic: bool = False,
    ) -> None:
        port = validate_bridge_port(port)
        self._automatic = automatic
        self._runtime: OriginRuntime = runtime if runtime is not None else EmbeddedOriginRuntime()
        self._methods = [
            rpc
            for rpc, attributes in (
                ("status", ("get_status",)),
                ("run_labtalk", ("run_labtalk",)),
                ("eval_labtalk", ("eval_str", "eval_float")),
                ("write_worksheet", ("write_worksheet",)),
            )
            if all(callable(getattr(self._runtime, attr, None)) for attr in attributes)
        ]
        self._dispatcher: UiDispatcher = (
            dispatcher if dispatcher is not None else create_default_dispatcher()
        )
        self._host = host
        self._requested_port = port
        self._bound_port: int = port
        self._pid = int(pid) if pid is not None else os.getpid()
        self._handshake_path = (
            handshake_path
            if handshake_path is not None
            else default_bridge_instance_path(pid=self._pid)
        )
        self._token = token if token is not None else generate_token()
        self._ui_timeout_s = ui_timeout_s
        self._conn_sem = threading.BoundedSemaphore(max(1, max_connections))
        self._indicator = (
            status_indicator if status_indicator is not None else BridgeStatusIndicator()
        )

        self._server_sock: socket.socket | None = None
        self._io_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._started_monotonic: float = 0.0
        self._started_at_iso: str = ""
        self._origin_version: str = "unknown"
        self._meta_lock = threading.Lock()
        self._last_project_path: str = ""
        self._last_active_window: str = ""
        self._running = False
        self._stopping = False
        self._shutdown_lock = threading.Lock()

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._bound_port

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def instance_id(self) -> str:
        return f"pid:{self._pid}"

    @property
    def token(self) -> str:
        return self._token

    @property
    def handshake_path(self) -> Path:
        return self._handshake_path

    @property
    def automatic(self) -> bool:
        """Whether the bridge follows its Origin window's lifetime."""
        return self._automatic

    @property
    def is_running(self) -> bool:
        return self._running and not self._stopping and not self._stop_event.is_set()

    def _update_cached_meta(
        self,
        *,
        project_path: str | None = None,
        active_window: str | None = None,
    ) -> None:
        with self._meta_lock:
            if project_path is not None:
                self._last_project_path = project_path
            if active_window is not None:
                self._last_active_window = active_window

    def get_live_project_info(self) -> tuple[str, str]:
        """Return ``(display_name, project_path)`` using live status on Origin's UI thread."""
        project_path = ""
        try:
            st = self._dispatcher.submit(self._runtime.get_status, timeout=0.5)
            project_path = str(st.get("project_path") or "")
            active_window = str(st.get("active_window") or "")
            self._update_cached_meta(project_path=project_path, active_window=active_window)
        except Exception:
            with self._meta_lock:
                project_path = self._last_project_path
        health = self._dispatcher.ui_health()
        display = format_project_display_name(
            project_path,
            window_title=health.main_window_title,
        )
        return display, project_path

    def _get_pill_menu_info(self) -> dict[str, Any]:
        project_name, project_path = self.get_live_project_info()
        return {
            "project_name": project_name,
            "project_path": project_path,
            "pid": self._pid,
            "port": self._bound_port,
        }

    def start(self) -> dict[str, Any]:
        """Start the UI dispatcher, TCP listener thread, and write handshake atomically."""
        with self._shutdown_lock:
            if self._running and not self._stopping:
                return self.handshake_payload()

            self._stop_event.clear()
            self._stopping = False
            sock: socket.socket | None = None
            try:
                set_shutdown = getattr(self._dispatcher, "set_on_shutdown", None)
                if callable(set_shutdown):
                    set_shutdown(self._stop_from_owner_close)
                self._dispatcher.start()

                # Query Origin metadata via dispatcher (same-thread fast path).
                try:
                    self._origin_version = self._dispatcher.submit(
                        self._runtime.get_origin_version,
                        timeout=5.0,
                    )
                except Exception:
                    self._origin_version = "unknown"

                with contextlib.suppress(Exception):
                    initial_status = self._dispatcher.submit(self._runtime.get_status, timeout=2.0)
                    if isinstance(initial_status, dict):
                        proj_path = str(initial_status.get("project_path") or "")
                        active_win = str(initial_status.get("active_window") or "")
                        self._update_cached_meta(project_path=proj_path, active_window=active_win)
                        if self._origin_version == "unknown" and initial_status.get(
                            "origin_version"
                        ):
                            self._origin_version = str(initial_status["origin_version"])

                sock = self._bind_listener_socket()
                self._bound_port = int(sock.getsockname()[1])

                self._server_sock = sock
                self._started_monotonic = time.monotonic()
                self._started_at_iso = datetime.now(UTC).isoformat()
                self._running = True

                payload = self.handshake_payload()
                write_handshake_atomic(self._handshake_path, payload)

                # Activate Origin-owned floating status pill.
                with contextlib.suppress(Exception):
                    self._indicator.activate(
                        port=self._bound_port,
                        main_hwnd=getattr(self._dispatcher, "main_hwnd", None),
                        pid=self._pid,
                        on_stop=None if self._automatic else self._stop_from_ux,
                        on_owner_close=self._stop_from_owner_close,
                        get_status_info=self._get_pill_menu_info,
                    )

                io_thread = threading.Thread(
                    target=self._accept_loop,
                    name="origin-mcp-bridge-io",
                    daemon=True,
                )
                self._io_thread = io_thread
                io_thread.start()
            except BaseException:
                self._running = False
                self._stopping = False
                self._stop_event.set()
                self._server_sock = None
                self._io_thread = None
                with contextlib.suppress(Exception):
                    self._indicator.deactivate()
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.close()
                with contextlib.suppress(Exception):
                    self._dispatcher.stop()
                remove_handshake_if_owned(
                    self._handshake_path,
                    expected_pid=self._pid,
                    expected_token=self._token,
                )
                raise
            return payload

    def _bind_listener_socket(self) -> socket.socket:
        """Bind loopback TCP socket, automatically falling back to OS ephemeral port 0.

        On Windows (Winsock2), ``SO_REUSEADDR`` permits a second process to double-bind an
        actively listening port instead of raising ``WSAEADDRINUSE``. We therefore set
        ``SO_EXCLUSIVEADDRUSE`` on Windows and ``SO_REUSEADDR`` on POSIX so a second Origin
        instance reliably receives ``WSAEADDRINUSE`` and falls back to ephemeral port ``0``.
        The caller owns dispatcher and handshake cleanup on every startup failure.
        """
        candidate_ports = (
            [self._requested_port]
            if self._requested_port == 0
            else [
                self._requested_port,
                0,
            ]
        )
        last_exc: OSError | None = None
        for port in candidate_ports:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                if sys.platform == "win32":
                    exclusive_opt = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
                    if exclusive_opt is not None:
                        with contextlib.suppress(OSError):
                            sock.setsockopt(socket.SOL_SOCKET, exclusive_opt, 1)
                else:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((self._host, port))
                sock.listen(16)
                sock.settimeout(0.2)
                return sock
            except OSError as exc:
                last_exc = exc
                with contextlib.suppress(OSError):
                    sock.close()
            except BaseException:
                with contextlib.suppress(OSError):
                    sock.close()
                raise

        assert last_exc is not None
        raise last_exc

    def handshake_payload(self) -> dict[str, Any]:
        """Return the handshake JSON dictionary written to the per-PID registry file."""
        with self._meta_lock:
            initial_project_path = self._last_project_path
        return {
            "protocol_version": PROTOCOL_VERSION,
            "instance_id": self.instance_id,
            "host": self._host,
            "port": self._bound_port,
            "token": self._token,
            "pid": self._pid,
            "origin_version": self._origin_version,
            "initial_project_path": initial_project_path,
            "started_at": self._started_at_iso,
            "bridge_version": BRIDGE_VERSION,
        }

    def _stop_from_ux(self) -> None:
        """Gracefully stop this bridge when triggered from the floating status pill menu."""
        append_bridge_log("Bridge stopped via floating status pill.")
        self.stop()

    def _stop_from_owner_close(self) -> None:
        """Cleanly tear down this bridge and remove its handshake when Origin's window closes."""
        append_bridge_log("Origin main window closing; tearing down bridge and handshake.")
        remove_handshake_if_owned(
            self._handshake_path,
            expected_pid=self._pid,
            expected_token=self._token,
        )
        self.stop()

    def stop(self) -> None:
        """Idempotently stop the TCP server, unregister UI pump, and remove owned handshake."""
        global _ACTIVE_BRIDGE
        with _ACTIVE_LOCK:
            if _ACTIVE_BRIDGE is self:
                _ACTIVE_BRIDGE = None
        # Hold _shutdown_lock ONLY to flip state and atomically steal sock/io_thread so a
        # concurrent UI-thread shutdown callback never deadlocks waiting on pill/dispatcher join.
        with self._shutdown_lock:
            sock = self._server_sock
            io_thread = self._io_thread
            was_active = self._running or sock is not None or io_thread is not None
            self._running = False
            self._stopping = True
            self._stop_event.set()
            self._server_sock = None
            self._io_thread = None

        if not was_active:
            remove_handshake_if_owned(
                self._handshake_path,
                expected_pid=self._pid,
                expected_token=self._token,
            )
            return

        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()

        if io_thread is not None and io_thread is not threading.current_thread():
            io_thread.join(timeout=2.0)

        try:
            with contextlib.suppress(Exception):
                self._indicator.deactivate()
            self._dispatcher.stop()
        finally:
            remove_handshake_if_owned(
                self._handshake_path,
                expected_pid=self._pid,
                expected_token=self._token,
            )

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set():
            sock = self._server_sock
            if sock is None:
                break
            try:
                conn, _addr = sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break

            if not self._conn_sem.acquire(blocking=False):
                with contextlib.suppress(OSError):
                    conn.close()
                continue

            worker = threading.Thread(
                target=self._handle_connection,
                args=(conn,),
                name="origin-mcp-bridge-conn",
                daemon=True,
            )
            worker.start()

    def _handle_connection(self, conn: socket.socket) -> None:
        should_stop_after_reply = False
        try:
            with conn:
                conn.settimeout(30.0)
                request_id = "unknown"
                try:
                    req = recv_frame(conn)
                    request_id = str(req.get("request_id") or "unknown")
                    response, should_stop_after_reply = self._dispatch_request(req, request_id)
                    send_frame(conn, response)
                except WireError as exc:
                    self._try_send_error(conn, request_id, exc)
                except ConnectionError:
                    return
                except TimeoutError as exc:
                    self._try_send_error(
                        conn,
                        request_id,
                        WireError("TIMEOUT", f"Socket read/write timed out: {exc}"),
                    )
                except Exception as exc:
                    self._try_send_error(
                        conn,
                        request_id,
                        WireError("INTERNAL_ERROR", f"Unhandled bridge error: {exc}"),
                    )
        finally:
            self._conn_sem.release()

        if should_stop_after_reply:
            threading.Thread(
                target=self._deferred_stop,
                name="origin-mcp-bridge-shutdown",
                daemon=True,
            ).start()

    def _deferred_stop(self) -> None:
        time.sleep(0.03)
        self.stop()

    def _try_send_error(self, conn: socket.socket, request_id: str, err: WireError) -> None:
        with contextlib.suppress(OSError):
            send_frame(
                conn,
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "request_id": request_id,
                    "ok": False,
                    "result": None,
                    "error": err.to_dict(),
                },
            )

    def _dispatch_request(
        self,
        req: dict[str, Any],
        request_id: str,
    ) -> tuple[dict[str, Any], bool]:
        global _ACTIVE_BRIDGE

        proto = req.get("protocol_version")
        if proto != PROTOCOL_VERSION:
            raise WireError(
                "INVALID_REQUEST",
                f"Unsupported protocol_version {proto!r}; expected {PROTOCOL_VERSION}.",
            )

        provided_token = str(req.get("token") or "")
        if not verify_token(provided_token, self._token):
            raise WireError(
                "AUTH_FAILED",
                "Invalid or missing Bearer token.",
                hint="Reload the current bridge.json handshake from the active Origin session.",
            )

        method = str(req.get("method") or "")
        params = req.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise WireError("INVALID_REQUEST", "'params' must be a JSON object.")

        # 1. Immediate IO-thread heartbeat (NEVER blocks on the Origin UI thread).
        if method == "heartbeat":
            health = self._dispatcher.ui_health()
            uptime_s = round(max(0.0, time.monotonic() - self._started_monotonic), 3)
            with self._meta_lock:
                last_project_path = self._last_project_path
                last_active_window = self._last_active_window
            return (
                self._ok_response(
                    request_id,
                    {
                        "alive": not self._stopping,
                        "instance_id": self.instance_id,
                        "pid": self._pid,
                        "uptime_s": uptime_s,
                        "origin_version": self._origin_version,
                        "bridge_version": BRIDGE_VERSION,
                        "methods": self._methods,
                        "project_guard": True,
                        "last_project_path": last_project_path,
                        "window_title": health.main_window_title,
                        "active_window": last_active_window,
                        "dispatcher_kind": health.dispatcher_kind,
                        "queue_depth": health.queue_depth,
                        "ui_busy": health.ui_busy,
                        "ui_busy_duration_s": health.ui_busy_duration_s,
                        "ui_blocked": health.ui_blocked,
                        "modal_dialog_title": health.modal_dialog_title,
                        "last_ui_tick_age_s": health.last_ui_tick_age_s,
                    },
                ),
                False,
            )

        # 2. Graceful stop: clear active singleton & owned handshake immediately so concurrent
        # start_bridge or discovery never observes a dying bridge during the 30ms deferred stop.
        if method == "stop_bridge":
            self._stopping = True
            with _ACTIVE_LOCK:
                if _ACTIVE_BRIDGE is self:
                    _ACTIVE_BRIDGE = None
            remove_handshake_if_owned(
                self._handshake_path,
                expected_pid=self._pid,
                expected_token=self._token,
            )
            return self._ok_response(request_id, {"stopped": True}), True

        # 3. UI-thread RPC methods.
        ui_timeout = float(params.get("timeout", self._ui_timeout_s))
        ui_timeout = max(0.1, min(ui_timeout, 300.0))
        expected = params.get("expected_project_path")

        def submit(fn: Callable[[], Any]) -> Any:
            if expected is None:
                return self._dispatcher.submit(fn, timeout=ui_timeout)
            if not isinstance(expected, str) or not expected:
                raise WireError("INVALID_REQUEST", "Invalid expected project path.")

            def guarded() -> Any:
                read_path = getattr(self._runtime, "get_project_path", None)
                actual = (
                    read_path()
                    if callable(read_path)
                    else self._runtime.get_status().get("project_path")
                )
                if (
                    not isinstance(actual, str)
                    or not actual
                    or (
                        ntpath.normcase(ntpath.normpath(actual))
                        != ntpath.normcase(ntpath.normpath(expected))
                    )
                ):
                    raise WireError(
                        "ORIGIN_TARGET_NOT_FOUND",
                        "The verified Origin project is no longer open or could not be read.",
                        details={"expected_project_path": expected, "actual_project_path": actual},
                        hint="Check the open project and select it again before retrying.",
                    )
                return fn()

            return self._dispatcher.submit(guarded, timeout=ui_timeout)

        try:
            if method in ("ping", "status"):
                result = self._dispatcher.submit(self._runtime.get_status, timeout=ui_timeout)
                if isinstance(result, dict):
                    self._update_cached_meta(
                        project_path=str(result.get("project_path") or ""),
                        active_window=str(result.get("active_window") or ""),
                    )
                return self._ok_response(request_id, result), False

            if method == "run_labtalk":
                script = params.get("script")
                if not isinstance(script, str):
                    raise WireError("INVALID_REQUEST", "'script' must be a string.")
                capture_log = bool(params.get("capture_log", True))
                read_only = bool(params.get("read_only", False))
                result = submit(
                    lambda: self._run_labtalk_on_runtime(
                        script, capture_log=capture_log, read_only=read_only
                    ),
                )
                if isinstance(result, dict) and result.get("active_window"):
                    self._update_cached_meta(active_window=str(result["active_window"]))
                return self._ok_response(request_id, result), False

            if method == "write_worksheet":
                book_name = params.get("book_name")
                columns = params.get("columns")
                sheet_index = params.get("sheet_index")
                sheet_name = params.get("sheet_name")
                start_row = params.get("start_row", 1)
                tail_policy = params.get("tail_policy", "clear_target_cols")
                if not isinstance(book_name, str) or not book_name.strip():
                    raise WireError("INVALID_REQUEST", "'book_name' must be a non-empty string.")
                if not isinstance(columns, list) or not columns:
                    raise WireError("INVALID_REQUEST", "'columns' must be a non-empty list.")
                if sheet_index is not None and (
                    isinstance(sheet_index, bool) or not isinstance(sheet_index, int)
                ):
                    raise WireError("INVALID_REQUEST", "'sheet_index' must be an integer or null.")
                if sheet_name is not None and not isinstance(sheet_name, str):
                    raise WireError("INVALID_REQUEST", "'sheet_name' must be a string or null.")
                if isinstance(start_row, bool) or not isinstance(start_row, int) or start_row < 1:
                    raise WireError("INVALID_REQUEST", "'start_row' must be an integer >= 1.")
                if tail_policy not in ("clear_target_cols", "preserve_tail"):
                    raise WireError(
                        "INVALID_REQUEST",
                        "'tail_policy' must be 'clear_target_cols' or 'preserve_tail'.",
                    )
                write_fn = getattr(self._runtime, "write_worksheet", None)
                if not callable(write_fn):
                    raise WireError(
                        "INVALID_REQUEST",
                        "Origin runtime does not support native 'write_worksheet'.",
                    )
                try:
                    result = submit(
                        lambda: write_fn(
                            book_name=book_name,
                            columns=columns,
                            sheet_index=sheet_index,
                            sheet_name=sheet_name,
                            start_row=start_row,
                            tail_policy=tail_policy,
                        ),
                    )
                except ValueError as exc:
                    raise WireError("INVALID_REQUEST", str(exc)) from exc
                if isinstance(result, dict) and result.get("active_window"):
                    self._update_cached_meta(active_window=str(result["active_window"]))
                return self._ok_response(request_id, result), False

            if method == "eval_labtalk":
                expr = params.get("expr")
                kind = str(params.get("kind", "str"))
                if not isinstance(expr, str):
                    raise WireError("INVALID_REQUEST", "'expr' must be a string.")
                if kind == "float":
                    val: Any = submit(lambda: self._runtime.eval_float(expr))
                else:
                    val = submit(lambda: self._runtime.eval_str(expr))
                return self._ok_response(request_id, {"value": val}), False
        except TimeoutError as exc:
            health = self._dispatcher.ui_health()
            details = {
                "ui_blocked": health.ui_blocked,
                "ui_busy": health.ui_busy,
                "modal_dialog_title": health.modal_dialog_title,
                "queue_depth": health.queue_depth,
                "ui_busy_duration_s": health.ui_busy_duration_s,
                "last_ui_tick_age_s": health.last_ui_tick_age_s,
            }
            # Distinguish legitimate slow LabTalk work (ui_busy=True, ui_blocked=False)
            # from a modal-dialog UI freeze (ui_blocked=True or pump stalled).
            if health.ui_busy and not health.ui_blocked:
                raise WireError(
                    "TIMEOUT",
                    f"Origin was busy executing '{method}' for more than {ui_timeout:.1f}s: {exc}",
                    details=details,
                    hint=(
                        "Origin's UI thread is actively running a long operation (not blocked by a "
                        "modal dialog). Wait for completion or retry with a larger timeout_s."
                    ),
                ) from exc
            raise WireError(
                "ORIGIN_UI_BLOCKED",
                f"Origin UI thread did not respond within {ui_timeout:.1f}s: {exc}",
                details=details,
                hint=(
                    "Origin's UI thread appears blocked (commonly by a modal dialog). "
                    "Dismiss any open dialog in Origin, then retry. Save any project "
                    "changes and close Origin normally if needed; reopening starts the Bridge."
                ),
            ) from exc
        except WireError:
            raise
        except Exception as exc:
            err_details: dict[str, Any] = {"method": method}
            for attr in ("log", "active_window", "elapsed_ms"):
                val = getattr(exc, attr, None)
                if val is not None:
                    err_details[attr] = val
            raise WireError(
                "LABTALK_RUNTIME_ERROR",
                f"Origin runtime error during '{method}': {exc}",
                details=err_details,
            ) from exc

        raise WireError("INVALID_REQUEST", f"Unknown bridge RPC method: {method!r}.")

    def _run_labtalk_on_runtime(
        self,
        script: str,
        *,
        capture_log: bool,
        read_only: bool,
    ) -> dict[str, Any]:
        try:
            return self._runtime.run_labtalk(script, capture_log=capture_log, read_only=read_only)
        except TypeError:
            # Support minimal custom/test runtimes that don't accept `read_only`.
            return self._runtime.run_labtalk(script, capture_log=capture_log)

    @staticmethod
    def _ok_response(request_id: str, result: dict[str, Any]) -> dict[str, Any]:
        return {
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "ok": True,
            "result": result,
            "error": None,
        }


def claim_automatic_start() -> bool:
    """Allow at most one automatic startup attempt per Origin process, even after RPC stop."""
    global _AUTO_START_CLAIMED
    with _ACTIVE_LOCK:
        if _AUTO_START_CLAIMED:
            return False
        _AUTO_START_CLAIMED = True
        return True


def get_active_bridge() -> OriginBridgeServer | None:
    """Return the active in-process bridge server singleton, if any."""
    with _ACTIVE_LOCK:
        return _ACTIVE_BRIDGE


def start_bridge(
    *,
    host: str = DEFAULT_BRIDGE_HOST,
    port: int = DEFAULT_BRIDGE_PORT,
    handshake_path: Path | None = None,
    runtime: OriginRuntime | None = None,
    dispatcher: UiDispatcher | None = None,
    pid: int | None = None,
    automatic: bool = False,
) -> dict[str, Any]:
    """Start (or return) the singleton Origin bridge server. Returns immediately to Origin."""
    port = validate_bridge_port(port)
    global _ACTIVE_BRIDGE
    with _ACTIVE_LOCK:
        if _ACTIVE_BRIDGE is not None and _ACTIVE_BRIDGE.is_running:
            return _ACTIVE_BRIDGE.handshake_payload()
        bridge = OriginBridgeServer(
            runtime=runtime,
            dispatcher=dispatcher,
            host=host,
            port=port,
            handshake_path=handshake_path,
            pid=pid,
            automatic=automatic,
        )
        info = bridge.start()
        _ACTIVE_BRIDGE = bridge
        return info


def stop_bridge() -> bool:
    """Stop the active in-process bridge singleton cleanly. Returns True if one was running."""
    global _ACTIVE_BRIDGE
    with _ACTIVE_LOCK:
        bridge = _ACTIVE_BRIDGE
        _ACTIVE_BRIDGE = None
    if bridge is None:
        return False
    with contextlib.suppress(Exception):
        bridge.stop()
    return True


_ATEXIT_REGISTERED: bool = bool(globals().get("_ATEXIT_REGISTERED", False))
if not _ATEXIT_REGISTERED:
    atexit.register(stop_bridge)
    _ATEXIT_REGISTERED = True
