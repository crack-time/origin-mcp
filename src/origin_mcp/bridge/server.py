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
import os
import socket
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from origin_mcp.bridge.dispatcher import UiDispatcher, create_default_dispatcher
from origin_mcp.bridge.runtime import EmbeddedOriginRuntime, OriginRuntime
from origin_mcp.bridge.ux import BridgeStatusIndicator, append_bridge_log
from origin_mcp.bridge.wire import (
    BRIDGE_VERSION,
    DEFAULT_BRIDGE_HOST,
    DEFAULT_BRIDGE_PORT,
    PROTOCOL_VERSION,
    WireError,
    default_bridge_handshake_path,
    generate_token,
    recv_frame,
    remove_handshake_safe,
    send_frame,
    verify_token,
    write_handshake_atomic,
)

_ACTIVE_LOCK = threading.Lock()
_ACTIVE_BRIDGE: OriginBridgeServer | None = None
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
        ui_timeout_s: float = 30.0,
        max_connections: int = _MAX_CONCURRENT_CONNS,
        status_indicator: BridgeStatusIndicator | None = None,
        tray_ico_path: Path | None = None,
    ) -> None:
        self._runtime: OriginRuntime = runtime if runtime is not None else EmbeddedOriginRuntime()
        self._dispatcher: UiDispatcher = (
            dispatcher if dispatcher is not None else create_default_dispatcher()
        )
        self._host = host
        self._requested_port = port
        self._bound_port: int = port
        self._handshake_path = (
            handshake_path if handshake_path is not None else default_bridge_handshake_path()
        )
        self._token = token if token is not None else generate_token()
        self._ui_timeout_s = ui_timeout_s
        self._conn_sem = threading.BoundedSemaphore(max(1, max_connections))
        self._indicator = (
            status_indicator
            if status_indicator is not None
            else BridgeStatusIndicator(tray_ico_path=tray_ico_path)
        )

        self._server_sock: socket.socket | None = None
        self._io_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._started_monotonic: float = 0.0
        self._started_at_iso: str = ""
        self._origin_version: str = "unknown"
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
    def token(self) -> str:
        return self._token

    @property
    def handshake_path(self) -> Path:
        return self._handshake_path

    @property
    def is_running(self) -> bool:
        return self._running and not self._stopping and not self._stop_event.is_set()

    def start(self) -> dict[str, Any]:
        """Start the UI dispatcher, TCP listener thread, and write handshake atomically."""
        with self._shutdown_lock:
            if self._running and not self._stopping:
                return self.handshake_payload()

            self._stop_event.clear()
            self._stopping = False
            self._dispatcher.start()

            # Query Origin version via dispatcher (uses same-thread fast path on Windows UI thread).
            try:
                self._origin_version = self._dispatcher.submit(
                    self._runtime.get_origin_version,
                    timeout=5.0,
                )
            except Exception:
                self._origin_version = "unknown"

            sock = self._bind_listener_socket()
            self._bound_port = int(sock.getsockname()[1])

            self._server_sock = sock
            self._started_monotonic = time.monotonic()
            self._started_at_iso = datetime.now(UTC).isoformat()
            self._running = True

            payload = self.handshake_payload()
            write_handshake_atomic(self._handshake_path, payload)

            # Activate live UX indicators (Windows system tray icon + Origin-owned floating pill).
            with contextlib.suppress(Exception):
                self._indicator.activate(
                    port=self._bound_port,
                    tray_hwnd=getattr(self._dispatcher, "hwnd", None),
                    main_hwnd=getattr(self._dispatcher, "main_hwnd", None),
                    on_stop=self._stop_from_ux,
                )

            self._io_thread = threading.Thread(
                target=self._accept_loop,
                name="origin-mcp-bridge-io",
                daemon=True,
            )
            self._io_thread.start()
            return payload

    def _bind_listener_socket(self) -> socket.socket:
        """Bind loopback TCP socket, automatically falling back to OS ephemeral port 0.

        On Windows with Hyper-V / WSL2 enabled, fixed high ports can fall inside Windows'
        dynamic excluded port ranges (WinError 10013 / EACCES) or be occupied (EADDRINUSE).
        Falling back to ``(host, 0)`` guarantees a clean non-excluded port recorded in
        ``bridge.json``. On fatal bind failure, stops the UI dispatcher to avoid leaking
        Win32 timers or message windows.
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
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((self._host, port))
                sock.listen(16)
                sock.settimeout(0.2)
                return sock
            except OSError as exc:
                last_exc = exc
                with contextlib.suppress(OSError):
                    sock.close()

        self._dispatcher.stop()
        assert last_exc is not None
        raise last_exc

    def handshake_payload(self) -> dict[str, Any]:
        """Return the handshake JSON dictionary written to ``bridge.json``."""
        return {
            "protocol_version": PROTOCOL_VERSION,
            "host": self._host,
            "port": self._bound_port,
            "token": self._token,
            "pid": os.getpid(),
            "origin_version": self._origin_version,
            "started_at": self._started_at_iso,
            "bridge_version": BRIDGE_VERSION,
        }

    def _stop_from_ux(self) -> None:
        """Gracefully stop this bridge when triggered from the floating status pill menu."""
        append_bridge_log("Bridge stopped via floating status pill.")
        self.stop()

    def stop(self) -> None:
        """Idempotently stop the TCP server, unregister UI pump, and remove ``bridge.json``."""
        global _ACTIVE_BRIDGE
        with _ACTIVE_LOCK:
            if _ACTIVE_BRIDGE is self:
                _ACTIVE_BRIDGE = None
        with self._shutdown_lock:
            if not self._running and self._server_sock is None:
                remove_handshake_safe(self._handshake_path)
                return
            self._running = False
            self._stopping = True
            self._stop_event.set()

            sock = self._server_sock
            self._server_sock = None
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()

            if self._io_thread is not None and self._io_thread is not threading.current_thread():
                self._io_thread.join(timeout=2.0)
            self._io_thread = None

            try:
                with contextlib.suppress(Exception):
                    self._indicator.deactivate()
                self._dispatcher.stop()
            finally:
                remove_handshake_safe(self._handshake_path)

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
            return (
                self._ok_response(
                    request_id,
                    {
                        "alive": True,
                        "pid": os.getpid(),
                        "uptime_s": uptime_s,
                        "origin_version": self._origin_version,
                        "bridge_version": BRIDGE_VERSION,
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

        # 2. Graceful stop: clear active singleton immediately so concurrent start_bridge
        # never hands out a dying bridge, then ACK client and tear down asynchronously.
        if method == "stop_bridge":
            self._stopping = True
            with _ACTIVE_LOCK:
                if _ACTIVE_BRIDGE is self:
                    _ACTIVE_BRIDGE = None
            return self._ok_response(request_id, {"stopped": True}), True

        # 3. UI-thread RPC methods.
        ui_timeout = float(params.get("timeout", self._ui_timeout_s))
        ui_timeout = max(0.1, min(ui_timeout, 300.0))

        try:
            if method in ("ping", "status"):
                result = self._dispatcher.submit(self._runtime.get_status, timeout=ui_timeout)
                return self._ok_response(request_id, result), False

            if method == "run_labtalk":
                script = params.get("script")
                if not isinstance(script, str):
                    raise WireError("INVALID_REQUEST", "'script' must be a string.")
                capture_log = bool(params.get("capture_log", True))
                read_only = bool(params.get("read_only", False))
                result = self._dispatcher.submit(
                    lambda: self._run_labtalk_on_runtime(
                        script, capture_log=capture_log, read_only=read_only
                    ),
                    timeout=ui_timeout,
                )
                return self._ok_response(request_id, result), False

            if method == "eval_labtalk":
                expr = params.get("expr")
                kind = str(params.get("kind", "str"))
                if not isinstance(expr, str):
                    raise WireError("INVALID_REQUEST", "'expr' must be a string.")
                if kind == "float":
                    val: Any = self._dispatcher.submit(
                        lambda: self._runtime.eval_float(expr),
                        timeout=ui_timeout,
                    )
                else:
                    val = self._dispatcher.submit(
                        lambda: self._runtime.eval_str(expr),
                        timeout=ui_timeout,
                    )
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
                    "Dismiss any open dialog in Origin, then retry or call "
                    "origin_status(stop_bridge=True) before closing Origin."
                ),
            ) from exc
        except WireError:
            raise
        except Exception as exc:
            raise WireError(
                "LABTALK_RUNTIME_ERROR",
                f"Origin runtime error during '{method}': {exc}",
                details={"method": method},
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
    tray_ico_path: Path | None = None,
) -> dict[str, Any]:
    """Start (or return) the singleton Origin bridge server. Returns immediately to Origin."""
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
            tray_ico_path=tray_ico_path,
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


atexit.register(stop_bridge)
