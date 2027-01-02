"""Stdlib-only wire framing, constant-time token auth, and atomic handshake IO.

Zero third-party dependencies so this module runs verbatim inside Origin 2027's
embedded Python interpreter.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import secrets
import socket
import struct
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: int = 1
BRIDGE_VERSION: str = "0.6.0"
REQUIRED_METHODS = ("status", "run_labtalk", "eval_labtalk", "write_worksheet")
DEFAULT_BRIDGE_HOST: str = "127.0.0.1"
DEFAULT_BRIDGE_PORT: int = 47631
MAX_FRAME_BYTES: int = 16 * 1024 * 1024  # 16 MiB
_HEADER_STRUCT = struct.Struct(">I")
_WINDOWS_TRANSIENT_WINERRORS = frozenset({5, 32, 33})


class WireError(Exception):
    """Structured error raised inside the embedded bridge."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details) if details is not None else {}
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "details": self.details,
            "hint": self.hint,
        }
        return payload


def generate_token() -> str:
    """Return a 256-bit cryptographically random hex token."""
    return secrets.token_hex(32)


def verify_token(provided: str, expected: str) -> bool:
    """Constant-time token comparison."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def encode_frame(payload: dict[str, Any], *, max_bytes: int = MAX_FRAME_BYTES) -> bytes:
    """Serialize *payload* into a 4-byte big-endian length-prefixed UTF-8 JSON frame."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > max_bytes:
        raise WireError(
            "INVALID_REQUEST",
            f"Frame size {len(raw)} exceeds maximum allowed {max_bytes} bytes.",
            details={"frame_bytes": len(raw), "max_bytes": max_bytes},
        )
    return _HEADER_STRUCT.pack(len(raw)) + raw


def _recv_exact(sock: socket.socket, nbytes: int) -> bytes:
    chunks: list[bytes] = []
    remaining = nbytes
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError(
                f"Connection closed with {remaining} of {nbytes} bytes still unread."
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
    """Write a framed JSON object to *sock*."""
    sock.sendall(encode_frame(payload, max_bytes=max_bytes))


def recv_frame(sock: socket.socket, *, max_bytes: int = MAX_FRAME_BYTES) -> dict[str, Any]:
    """Read and decode a single framed JSON object from *sock*."""
    header = _recv_exact(sock, _HEADER_STRUCT.size)
    (length,) = _HEADER_STRUCT.unpack(header)
    if length <= 0 or length > max_bytes:
        raise WireError(
            "INVALID_REQUEST",
            f"Frame length {length} outside valid range 1..{max_bytes}.",
            details={"frame_bytes": length, "max_bytes": max_bytes},
        )
    body = _recv_exact(sock, length)
    try:
        decoded = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WireError("INVALID_REQUEST", f"Invalid JSON payload: {exc}") from exc
    if not isinstance(decoded, dict):
        raise WireError("INVALID_REQUEST", "Expected JSON object frame payload.")
    return decoded


def _normalize_drive_only(value: str) -> str:
    """Prevent drive-only env values like ``'C:'`` from becoming drive-relative paths."""
    if len(value) == 2 and value[0].isalpha() and value[1] == ":":
        return f"{value}\\"
    return value


def validate_bridge_port(value: int | str) -> int:
    """Port 0 requests an OS-assigned port; all other ports must be 1..65535."""
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("Bridge port must be an integer in 0..65535 (0 = automatic)")
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Bridge port must be an integer in 0..65535 (0 = automatic)") from exc
    if not 0 <= port <= 65535:
        raise ValueError("Bridge port must be in 0..65535 (0 = automatic)")
    return port


def default_bridge_temp_dir() -> Path:
    """Resolve the bridge temp directory identically to ``paths.default_windows_temp_dir``."""
    temp_override = (os.environ.get("ORIGIN_MCP_TEMP_DIR") or "").strip()
    if temp_override:
        return Path(_normalize_drive_only(temp_override))
    if sys.platform == "win32" or os.name == "nt":
        for var in ("TEMP", "TMP"):
            raw = (os.environ.get(var) or "").strip()
            if not raw:
                continue
            candidate = Path(_normalize_drive_only(raw))
            with contextlib.suppress(OSError):
                if candidate.is_dir():
                    return candidate
    return Path(tempfile.gettempdir())


def explicit_bridge_handshake_path() -> Path | None:
    """Return the explicitly pinned handshake path from ``ORIGIN_MCP_BRIDGE_HANDSHAKE``, if set."""
    override = (os.environ.get("ORIGIN_MCP_BRIDGE_HANDSHAKE") or "").strip()
    if override:
        return Path(_normalize_drive_only(override))
    return None


def default_bridge_instances_dir() -> Path:
    """Return the per-PID bridge registry directory (``<temp>/origin-mcp/instances``)."""
    return default_bridge_temp_dir() / "origin-mcp" / "instances"


def default_bridge_instance_path(pid: int | None = None) -> Path:
    """Return this Origin process's handshake path (pinned override or per-PID registry file)."""
    explicit = explicit_bridge_handshake_path()
    if explicit is not None:
        return explicit
    effective_pid = os.getpid() if pid is None else int(pid)
    return default_bridge_instances_dir() / f"bridge-{effective_pid}.json"


def default_bridge_handshake_path() -> Path:
    """Return the explicit or legacy single-file handshake path on the bridge host."""
    explicit = explicit_bridge_handshake_path()
    if explicit is not None:
        return explicit
    return default_bridge_temp_dir() / "origin-mcp" / "bridge.json"


def replace_file_with_retry(
    src: Path,
    dst: Path,
    *,
    retries: int = 5,
    retry_delay_s: float = 0.05,
) -> None:
    """Atomically replace *dst* with *src*, retrying brief Windows sharing violations."""
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt >= attempts - 1:
                raise
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror not in _WINDOWS_TRANSIENT_WINERRORS or attempt >= attempts - 1:
                raise
        time.sleep(retry_delay_s * (attempt + 1))


def write_handshake_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write the bridge handshake JSON file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".bridge-", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o600)
        replace_file_with_retry(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def remove_handshake_safe(path: Path) -> None:
    """Best-effort removal of the bridge handshake file on shutdown."""
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def remove_handshake_if_owned(
    path: Path,
    *,
    expected_pid: int,
    expected_token: str,
) -> bool:
    """Remove *path* only when it still belongs to ``(expected_pid, expected_token)``."""
    try:
        if not path.is_file():
            return False
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return False
        file_pid = raw.get("pid")
        file_token = str(raw.get("token") or "")
        if file_pid != expected_pid or not verify_token(file_token, expected_token):
            return False
    except (OSError, ValueError, TypeError):
        return False
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)
        return True
    return False
