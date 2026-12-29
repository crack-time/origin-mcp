"""Resilient TCP bridge client with handshake discovery and modal-dialog UI-block detection."""

from __future__ import annotations

import socket
import uuid
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from origin_mcp.protocol import (
    PROTOCOL_VERSION,
    BridgeRequest,
    BridgeResponse,
    ErrorCode,
    HandshakeInfo,
    OriginMCPError,
    read_handshake,
    recv_frame,
    send_frame,
)
from origin_mcp.wsl_path import default_handshake_path


class HeartbeatResult(BaseModel):
    """Structured result returned immediately by the bridge IO thread."""

    model_config = ConfigDict(extra="allow")

    alive: bool
    pid: int
    uptime_s: float
    origin_version: str = "unknown"
    bridge_version: str = "0.1.0"
    dispatcher_kind: str = "unknown"
    queue_depth: int = 0
    ui_busy: bool = False
    ui_busy_duration_s: float = 0.0
    ui_blocked: bool = False
    modal_dialog_title: str | None = None
    last_ui_tick_age_s: float = 0.0


class OriginBridgeClient:
    """Loopback TCP client for the Windows Origin 2027 embedded bridge.

    Automatically distinguishes between:
    - ``BRIDGE_UNREACHABLE`` (handshake missing / connection refused / heartbeat dead)
    - ``ORIGIN_UI_BLOCKED`` (IO-thread heartbeat succeeds while UI-thread is blocked by a modal)
    - ``TIMEOUT`` (IO-thread heartbeat confirms Origin is actively executing a slow task)
    """

    def __init__(
        self,
        *,
        handshake_path: Path | None = None,
        connect_timeout_s: float = 2.0,
        default_timeout_s: float = 30.0,
        heartbeat_timeout_s: float = 1.5,
    ) -> None:
        self._explicit_handshake_path = handshake_path
        self._connect_timeout_s = connect_timeout_s
        self._default_timeout_s = default_timeout_s
        self._heartbeat_timeout_s = heartbeat_timeout_s

    @property
    def handshake_path(self) -> Path:
        if self._explicit_handshake_path is not None:
            return self._explicit_handshake_path
        return default_handshake_path()

    def load_handshake(self) -> HandshakeInfo:
        """Read and validate the current bridge handshake file."""
        return read_handshake(self.handshake_path)

    def _raw_rpc(
        self,
        handshake: HandshakeInfo,
        method: str,
        params: dict[str, Any],
        *,
        socket_timeout_s: float,
    ) -> BridgeResponse:
        request = BridgeRequest(
            protocol_version=PROTOCOL_VERSION,
            request_id=uuid.uuid4().hex,
            token=handshake.token,
            method=method,
            params=params,
        )
        try:
            sock = socket.create_connection(
                (handshake.host, handshake.port),
                timeout=min(self._connect_timeout_s, socket_timeout_s),
            )
        except OSError as exc:
            raise OriginMCPError(
                ErrorCode.BRIDGE_UNREACHABLE,
                f"Cannot connect to Origin bridge at {handshake.host}:{handshake.port}: {exc}",
                details={
                    "host": handshake.host,
                    "port": handshake.port,
                    "handshake_path": str(self.handshake_path),
                },
                hint=(
                    "Ensure Origin 2027 is open and click 'Origin MCP Bridge Start' "
                    "in Origin's Apps Gallery."
                ),
            ) from exc

        with sock:
            sock.settimeout(socket_timeout_s)
            try:
                send_frame(sock, request.model_dump(mode="json"))
                raw_resp = recv_frame(sock)
            except TimeoutError as exc:
                raise TimeoutError(
                    f"RPC '{method}' timed out after {socket_timeout_s:.2f}s."
                ) from exc
            except ConnectionError as exc:
                raise OriginMCPError(
                    ErrorCode.BRIDGE_UNREACHABLE,
                    f"Connection to Origin bridge dropped during '{method}': {exc}",
                    details={"method": method, "host": handshake.host, "port": handshake.port},
                ) from exc

        try:
            return BridgeResponse.model_validate(raw_resp)
        except ValidationError as exc:
            raise OriginMCPError(
                ErrorCode.INTERNAL_ERROR,
                f"Bridge returned a malformed response envelope for '{method}': {exc}",
                details={"method": method},
            ) from exc

    def heartbeat(self, *, timeout: float | None = None) -> HeartbeatResult:
        """Probe the bridge's IO thread directly (never waits for Origin's UI thread)."""
        handshake = self.load_handshake()
        hb_timeout = timeout if timeout is not None else self._heartbeat_timeout_s
        try:
            resp = self._raw_rpc(handshake, "heartbeat", {}, socket_timeout_s=hb_timeout)
        except TimeoutError as exc:
            raise OriginMCPError(
                ErrorCode.BRIDGE_UNREACHABLE,
                f"Bridge IO heartbeat timed out after {hb_timeout:.2f}s.",
                details={"host": handshake.host, "port": handshake.port},
                hint="Origin may have exited or hung completely; check the Windows Origin window.",
            ) from exc

        if not resp.ok:
            if resp.error is not None:
                raise OriginMCPError.from_payload(resp.error)
            raise OriginMCPError(ErrorCode.INTERNAL_ERROR, "Bridge heartbeat returned ok=False.")

        try:
            return HeartbeatResult.model_validate(resp.result or {})
        except ValidationError as exc:
            raise OriginMCPError(
                ErrorCode.INTERNAL_ERROR,
                f"Bridge returned malformed heartbeat payload: {exc}",
            ) from exc

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Execute an authenticated bridge RPC with automatic UI-block vs busy-timeout diagnosis."""
        handshake = self.load_handshake()
        rpc_timeout = timeout if timeout is not None else self._default_timeout_s
        call_params = dict(params) if params is not None else {}
        if method not in ("heartbeat", "stop_bridge") and "timeout" not in call_params:
            call_params["timeout"] = rpc_timeout

        # Allow a tiny wire margin above the server-side UI wait so server-reported
        # ORIGIN_UI_BLOCKED / TIMEOUT responses arrive cleanly before the client socket times out.
        sock_timeout = (
            rpc_timeout + 0.75 if method not in ("heartbeat", "stop_bridge") else rpc_timeout
        )

        try:
            resp = self._raw_rpc(handshake, method, call_params, socket_timeout_s=sock_timeout)
        except TimeoutError as exc:
            if method in ("heartbeat", "stop_bridge"):
                raise OriginMCPError(
                    ErrorCode.TIMEOUT,
                    f"Bridge RPC '{method}' timed out after {rpc_timeout:.2f}s.",
                    details={"method": method, "timeout_s": rpc_timeout},
                ) from exc
            # Probe IO-thread heartbeat to distinguish modal block, busy task, or dead bridge.
            try:
                hb = self.heartbeat(timeout=self._heartbeat_timeout_s)
            except OriginMCPError:
                raise OriginMCPError(
                    ErrorCode.BRIDGE_UNREACHABLE,
                    (
                        f"RPC '{method}' timed out after {rpc_timeout:.2f}s and IO heartbeat "
                        "also failed."
                    ),
                    details={"method": method, "timeout_s": rpc_timeout},
                    hint="Verify Origin 2027 is still running and restart the Origin MCP Bridge.",
                ) from exc

            if hb.ui_busy and not hb.ui_blocked:
                raise OriginMCPError(
                    ErrorCode.TIMEOUT,
                    (
                        f"Origin was busy executing '{method}' for more than {rpc_timeout:.2f}s "
                        f"(ui_busy_duration_s={hb.ui_busy_duration_s})."
                    ),
                    details={
                        "method": method,
                        "timeout_s": rpc_timeout,
                        "heartbeat": hb.model_dump(mode="json"),
                    },
                    hint=(
                        "Origin is actively processing a long operation (not blocked by a modal "
                        "dialog). Wait for completion or retry with a larger timeout_s."
                    ),
                ) from exc

            modal_info = (
                f" (active dialog: {hb.modal_dialog_title!r})" if hb.modal_dialog_title else ""
            )
            raise OriginMCPError(
                ErrorCode.ORIGIN_UI_BLOCKED,
                (
                    f"Origin's UI thread did not respond to '{method}' within {rpc_timeout:.2f}s, "
                    f"while the bridge IO thread is alive{modal_info}."
                ),
                details={
                    "method": method,
                    "timeout_s": rpc_timeout,
                    "heartbeat": hb.model_dump(mode="json"),
                },
                hint=(
                    "Origin is alive but its UI thread is blocked (typically by a modal dialog). "
                    "Dismiss the dialog in Origin, then retry or call "
                    "origin_status(stop_bridge=True) before closing Origin."
                ),
            ) from exc

        if not resp.ok:
            if resp.error is not None:
                raise OriginMCPError.from_payload(resp.error)
            raise OriginMCPError(
                ErrorCode.INTERNAL_ERROR,
                f"Bridge RPC '{method}' failed without an error payload.",
            )

        return dict(resp.result or {})

    def status(self, *, timeout: float | None = None) -> dict[str, Any]:
        """Query Origin UI-thread status (version, active project, window, visibility)."""
        return self.call("status", {}, timeout=timeout)

    def run_labtalk(
        self,
        script: str,
        *,
        capture_log: bool = True,
        read_only: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Execute a LabTalk script on Origin's UI thread."""
        params: dict[str, Any] = {"script": script, "capture_log": capture_log}
        if read_only:
            params["read_only"] = True
        return self.call("run_labtalk", params, timeout=timeout)

    def eval_labtalk(
        self,
        expr: str,
        *,
        kind: str = "str",
        timeout: float | None = None,
    ) -> Any:
        """Evaluate a LabTalk string or float expression on Origin's UI thread."""
        res = self.call("eval_labtalk", {"expr": expr, "kind": kind}, timeout=timeout)
        return res.get("value")

    def stop_bridge(self, *, timeout: float = 3.0) -> dict[str, Any]:
        """Gracefully stop the remote Origin bridge so Origin can close cleanly."""
        return self.call("stop_bridge", {}, timeout=timeout)
