"""Versioned length-prefixed JSON wire protocol, auth, handshake, and error taxonomy."""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import secrets
import socket
import struct
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from origin_mcp.bridge.wire import PROTOCOL_VERSION as PROTOCOL_VERSION
from origin_mcp.bridge.wire import replace_file_with_retry

DEFAULT_BRIDGE_HOST: str = "127.0.0.1"
DEFAULT_BRIDGE_PORT: int = 47631
MAX_FRAME_BYTES: int = 16 * 1024 * 1024  # 16 MiB
_HEADER_STRUCT = struct.Struct(">I")


class ErrorCode(StrEnum):
    """Structured error taxonomy shared between MCP server, client, and bridge."""

    ORIGIN_UI_BLOCKED = "ORIGIN_UI_BLOCKED"
    BRIDGE_UNREACHABLE = "BRIDGE_UNREACHABLE"
    AMBIGUOUS_ORIGIN_TARGET = "AMBIGUOUS_ORIGIN_TARGET"
    ORIGIN_TARGET_NOT_FOUND = "ORIGIN_TARGET_NOT_FOUND"
    AUTH_FAILED = "AUTH_FAILED"
    LABTALK_SYNTAX_ERROR = "LABTALK_SYNTAX_ERROR"
    LABTALK_RUNTIME_ERROR = "LABTALK_RUNTIME_ERROR"
    DATA_BINDING_MISMATCH = "DATA_BINDING_MISMATCH"
    LABEL_DRIFT_DETECTED = "LABEL_DRIFT_DETECTED"
    PATH_STAGING_ERROR = "PATH_STAGING_ERROR"
    TIMEOUT = "TIMEOUT"
    INVALID_REQUEST = "INVALID_REQUEST"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class ErrorPayload(BaseModel):
    """Wire representation of a structured error."""

    model_config = ConfigDict(extra="forbid")

    code: ErrorCode
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    hint: str | None = None


class OriginMCPError(Exception):
    """Typed domain exception carrying an explicit ErrorCode and recovery hint."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, Any] = dict(details) if details is not None else {}
        self.hint = hint

    def to_payload(self) -> ErrorPayload:
        return ErrorPayload(
            code=self.code,
            message=self.message,
            details=self.details,
            hint=self.hint,
        )

    def to_dict(self) -> dict[str, Any]:
        return self.to_payload().model_dump(mode="json")

    @classmethod
    def from_payload(cls, payload: ErrorPayload) -> OriginMCPError:
        return cls(
            code=payload.code,
            message=payload.message,
            details=payload.details,
            hint=payload.hint,
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OriginMCPError:
        raw_code = str(data.get("code", ErrorCode.INTERNAL_ERROR.value))
        try:
            code = ErrorCode(raw_code)
        except ValueError:
            code = ErrorCode.INTERNAL_ERROR
        return cls(
            code=code,
            message=str(data.get("message", "Unknown bridge error")),
            details=dict(data.get("details") or {}),
            hint=data.get("hint") if isinstance(data.get("hint"), str) else None,
        )


class HandshakeInfo(BaseModel):
    """Bridge discovery handshake written atomically by the Windows Origin bridge."""

    model_config = ConfigDict(extra="ignore")

    protocol_version: int = Field(default=PROTOCOL_VERSION, ge=1)
    instance_id: str | None = None
    host: str = Field(default=DEFAULT_BRIDGE_HOST, min_length=1)
    port: int = Field(ge=1, le=65535)
    token: str = Field(min_length=16)
    pid: int = Field(ge=1)
    origin_version: str = Field(default="unknown")
    initial_project_path: str = Field(default="")
    started_at: str = Field(min_length=1)
    bridge_version: str = Field(default="0.1.0")

    @property
    def resolved_instance_id(self) -> str:
        """Stable identifier for this Origin instance (defaults to ``pid:<pid>``)."""
        return self.instance_id or f"pid:{self.pid}"


class BridgeRequest(BaseModel):
    """Authenticated RPC request envelope."""

    model_config = ConfigDict(extra="forbid")

    protocol_version: int = Field(default=PROTOCOL_VERSION, ge=1)
    request_id: str = Field(min_length=1)
    token: str = Field(min_length=1)
    method: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)


class BridgeResponse(BaseModel):
    """RPC response envelope."""

    model_config = ConfigDict(extra="forbid")

    protocol_version: int = Field(default=PROTOCOL_VERSION, ge=1)
    request_id: str = Field(min_length=1)
    ok: bool
    result: dict[str, Any] | None = None
    error: ErrorPayload | None = None


def generate_token() -> str:
    """Generate a cryptographically random 256-bit hex Bearer token."""
    return secrets.token_hex(32)


def verify_token(provided: str, expected: str) -> bool:
    """Constant-time verification of a 256-bit Bearer token."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def encode_frame(payload: dict[str, Any], *, max_bytes: int = MAX_FRAME_BYTES) -> bytes:
    """Encode a JSON-serializable dict as a 4-byte big-endian length-prefixed UTF-8 frame."""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > max_bytes:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"Encoded frame size {len(body)} exceeds limit of {max_bytes} bytes.",
            details={"frame_bytes": len(body), "max_bytes": max_bytes},
        )
    return _HEADER_STRUCT.pack(len(body)) + body


def decode_frame_header(header: bytes, *, max_bytes: int = MAX_FRAME_BYTES) -> int:
    """Decode and validate a 4-byte big-endian payload length header."""
    if len(header) != _HEADER_STRUCT.size:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"Truncated frame header: expected {_HEADER_STRUCT.size} bytes, got {len(header)}.",
        )
    (length,) = _HEADER_STRUCT.unpack(header)
    if length <= 0 or length > max_bytes:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"Frame length {length} out of allowed bounds (1..{max_bytes}).",
            details={"frame_bytes": length, "max_bytes": max_bytes},
        )
    return int(length)


def _recv_exact(sock: socket.socket, nbytes: int) -> bytes:
    """Read exactly *nbytes* from *sock*, looping across partial TCP reads."""
    chunks: list[bytes] = []
    remaining = nbytes
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError(
                f"Socket closed prematurely with {remaining} of {nbytes} bytes remaining."
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send_frame(
    sock: socket.socket,
    payload: dict[str, Any],
    *,
    max_bytes: int = MAX_FRAME_BYTES,
) -> None:
    """Send one length-prefixed UTF-8 JSON frame over a TCP socket."""
    frame = encode_frame(payload, max_bytes=max_bytes)
    sock.sendall(frame)


def recv_frame(sock: socket.socket, *, max_bytes: int = MAX_FRAME_BYTES) -> dict[str, Any]:
    """Receive and decode one length-prefixed UTF-8 JSON frame from a TCP socket."""
    header = _recv_exact(sock, _HEADER_STRUCT.size)
    length = decode_frame_header(header, max_bytes=max_bytes)
    raw = _recv_exact(sock, length)
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"Malformed UTF-8 JSON frame: {exc}",
        ) from exc
    if not isinstance(decoded, dict):
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "Frame payload must be a JSON object.",
        )
    return decoded


def write_handshake_atomic(path: Path, info: HandshakeInfo) -> None:
    """Atomically write *info* to *path* using a same-directory temporary file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = info.model_dump_json(indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".bridge-",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix":
            # DrvFs (/mnt/c) may ignore POSIX chmod; safe to continue.
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o600)
        replace_file_with_retry(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def update_required(message: str, *, component: str, **details: Any) -> OriginMCPError:
    action = (
        "Update the MCP executable in the client's launch environment, then run "
        '`origin-mcp setup --origin-user-files "<verified User Files Folder>"` '
        "from that release and reconnect the MCP client."
        if component == "mcp"
        else 'Run `origin-mcp setup --origin-user-files "<verified User Files Folder>"` '
        "from the matching MCP release. Open Origin normally with that profile "
        "to load the updated Bridge."
    )
    return OriginMCPError(
        ErrorCode.INVALID_REQUEST,
        message,
        details={"update_required": True, "update_component": component, **details},
        hint=action,
    )


def protocol_mismatch(info: HandshakeInfo, bridge_protocol: int) -> OriginMCPError:
    return update_required(
        f"Protocol version mismatch: Bridge uses v{bridge_protocol}, "
        f"MCP expects v{PROTOCOL_VERSION}. Update is required.",
        component="mcp" if bridge_protocol > PROTOCOL_VERSION else "bridge",
        bridge_protocol_version=bridge_protocol,
        expected_protocol_version=PROTOCOL_VERSION,
        bridge_version=info.bridge_version,
        pid=info.pid,
    )


def read_handshake(path: Path, *, check_protocol: bool = True) -> HandshakeInfo:
    """Read and validate a bridge handshake file."""
    if not path.exists():
        raise OriginMCPError(
            ErrorCode.BRIDGE_UNREACHABLE,
            f"Bridge handshake file not found: {path}",
            details={"handshake_path": str(path)},
            hint=(
                "Open Windows Origin 2026/2027 using the registered profile. "
                "Check the installation with origin-mcp doctor."
            ),
        )
    try:
        raw_text = path.read_text(encoding="utf-8")
        raw_data = json.loads(raw_text)
        info = HandshakeInfo.model_validate(raw_data)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
        raise OriginMCPError(
            ErrorCode.BRIDGE_UNREACHABLE,
            f"Invalid bridge handshake file at {path}: {exc}",
            details={"handshake_path": str(path)},
            hint="Restart the Origin MCP Bridge in Origin to regenerate a clean handshake file.",
        ) from exc

    if check_protocol and info.protocol_version != PROTOCOL_VERSION:
        raise protocol_mismatch(info, info.protocol_version)
    return info
