"""Persistent per-Windows-user binding and uninstall receipts, outside the App refresh."""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
import secrets
import socket
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from origin_mcp.bridge.autostart import _atomic_write
from origin_mcp.paths import is_windows, to_local_path, to_origin_windows_path
from origin_mcp.protocol import ErrorCode, OriginMCPError

BINDING_FILE = ".origin-mcp-installation.json"
LOCK_FILE = ".origin-mcp-setup.lock"
_INSTALL_LOCK = threading.Lock()
_LOCK_OPEN_FLAGS = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)


class _LockRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = 1
    token: str = Field(pattern=r"^[0-9a-f]{32}$")
    os: str
    host: str
    pid: int = Field(gt=0)
    created_at: float


def _pid_alive(lock_os: str, lock_host: str, pid: int) -> bool | None:
    """Return True/False only for same-OS, same-host PIDs; None when cross-OS/host."""
    if lock_os != os.name or lock_host != socket.gethostname():
        return None
    if os.name == "nt":
        windll: Any = getattr(ctypes, "WinDLL", None)
        if windll is None:
            return None
        kernel32 = windll("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            get_last_error: Any = getattr(ctypes, "get_last_error", None)
            return True if get_last_error is None else bool(get_last_error() != 87)
        try:
            exit_code = ctypes.c_uint32(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True
            return bool(exit_code.value == 259)  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _write_all_and_sync(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(data):
        step = os.write(fd, view[written:])
        if step <= 0:
            raise OSError("Short write while creating installer lock file")
        written += step
    os.fsync(fd)


def _acquire_lock_file(path: Path) -> _LockRecord:
    record = _LockRecord(
        token=secrets.token_hex(16),
        os=os.name,
        host=socket.gethostname(),
        pid=os.getpid(),
        created_at=time.time(),
    )
    payload = record.model_dump_json().encode("utf-8")
    for _ in range(4):
        try:
            fd = os.open(path, _LOCK_OPEN_FLAGS, 0o600)
        except FileExistsError:
            try:
                raw = plain_bytes(path)
            except OSError as exc:
                raise OriginMCPError(
                    ErrorCode.PATH_STAGING_ERROR,
                    "The Origin MCP installation is busy. Retry the same command.",
                    details={"path": str(path), "reason": "unreadable", "detail": str(exc)},
                ) from exc
            if raw is None:
                continue
            if raw == b"":
                # Never steal a fresh empty lock file still being initialized.
                raise OriginMCPError(
                    ErrorCode.PATH_STAGING_ERROR,
                    "The Origin MCP installation is busy. Retry the same command.",
                    details={"path": str(path), "reason": "initializing"},
                ) from None
            try:
                holder = _LockRecord.model_validate_json(raw)
            except ValidationError as exc:
                raise _error("Unexpected installer lock content", path) from exc
            alive = _pid_alive(holder.os, holder.host, holder.pid)
            if alive is None:
                raise OriginMCPError(
                    ErrorCode.PATH_STAGING_ERROR,
                    (
                        f"The Origin MCP installation is locked by another environment "
                        f"(os={holder.os}, pid={holder.pid}). Retry after it finishes."
                    ),
                    details={"path": str(path), "holder": holder.model_dump()},
                ) from None
            if alive:
                raise OriginMCPError(
                    ErrorCode.PATH_STAGING_ERROR,
                    "The Origin MCP installation is busy. Retry the same command.",
                    details={"path": str(path), "holder": holder.model_dump()},
                ) from None
            # Reclaim a dead same-OS lock via an ABA-immune claim keyed by its token.
            claim = path.with_name(f".origin-mcp-setup.reclaim-{holder.token}")
            try:
                claim_fd = os.open(claim, _LOCK_OPEN_FLAGS, 0o600)
            except FileExistsError as exc:
                raise OriginMCPError(
                    ErrorCode.PATH_STAGING_ERROR,
                    "The Origin MCP installation is busy. Retry the same command.",
                    details={"path": str(path), "holder": holder.model_dump()},
                ) from exc
            try:
                os.close(claim_fd)
                current_raw = plain_bytes(path)
                if current_raw is not None:
                    try:
                        current = _LockRecord.model_validate_json(current_raw)
                    except ValidationError:
                        current = None
                    if (
                        current is not None
                        and current.token == holder.token
                        and _pid_alive(current.os, current.host, current.pid) is False
                    ):
                        path.unlink(missing_ok=True)
            finally:
                with contextlib.suppress(OSError):
                    claim.unlink(missing_ok=True)
            continue
        except OSError as exc:
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                "The Origin MCP installation is busy. Retry the same command.",
                details={"path": str(path), "detail": str(exc)},
            ) from exc
        try:
            _write_all_and_sync(fd, payload)
        except Exception:
            with contextlib.suppress(OSError):
                os.close(fd)
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
            raise
        os.close(fd)
        return record
    raise OriginMCPError(
        ErrorCode.PATH_STAGING_ERROR,
        "The Origin MCP installation is busy. Retry the same command.",
        details={"path": str(path)},
    )


def _release_lock_file(path: Path, token: str) -> None:
    with contextlib.suppress(OSError, OriginMCPError, ValidationError):
        raw = plain_bytes(path)
        if raw is None:
            return
        current = _LockRecord.model_validate_json(raw)
        if current.token == token:
            path.unlink(missing_ok=True)


@contextmanager
def installation_lock(apps: Path) -> Iterator[None]:
    """Serialize refresh, binding, and uninstall across both WSL and Windows."""
    path = apps / LOCK_FILE
    with _INSTALL_LOCK:
        record = _acquire_lock_file(path)
        try:
            yield
        finally:
            _release_lock_file(path, record.token)


def portable_path(path: Path) -> str:
    resolved = path.resolve()
    # Native Windows and WSL on a mounted Windows drive must persist the same
    # representation. Local POSIX directories also support offline tests.
    if is_windows() or resolved.parts[:2] == ("/", "mnt"):
        return to_origin_windows_path(resolved)
    return str(resolved)


def _error(message: str, path: Path) -> OriginMCPError:
    return OriginMCPError(
        ErrorCode.PATH_STAGING_ERROR,
        message,
        details={"path": str(path)},
        hint="Complete uninstall-bridge for the original installation before switching profiles.",
    )


def plain_bytes(path: Path) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise _error("Unexpected installation or handshake entry; retained", path)
    return path.read_bytes()


class StopReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    pid: int = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @classmethod
    def from_snapshot(cls, path: Path, pid: int, raw: bytes) -> StopReceipt:
        return cls(path=portable_path(path), pid=pid, sha256=hashlib.sha256(raw).hexdigest())

    def matches(self, raw: bytes) -> bool:
        return hashlib.sha256(raw).hexdigest() == self.sha256


class InstallationState(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origin_user_files: str
    stopped: list[StopReceipt] = Field(default_factory=list)


class Installation:
    def __init__(
        self,
        apps: Path,
        uff: Path | None,
        *,
        recover_first_write: bool = False,
        require_complete_path: bool = False,
    ) -> None:
        self.path = apps / BINDING_FILE
        self.original = plain_bytes(self.path)
        self.state: InstallationState | None = None
        if self.original is not None:
            try:
                self.state = InstallationState.model_validate_json(self.original)
                bound = to_local_path(self.state.origin_user_files)
                if uff is not None and not bound.samefile(uff):
                    raise _error(
                        f"Already bound to Origin User Files Folder {bound}; "
                        "fully uninstall the original installation first",
                        self.path,
                    )
            except ValidationError as exc:
                # The old installer wrote the binding directly. For an existing
                # unregistered App, recover only if the complete quoted path survived.
                if recover_first_write and uff is not None:
                    expected = self._reservation(uff)
                    path_field = expected.rsplit(b',"stopped":', 1)[0]
                    if (
                        len(self.original) < len(expected)
                        and expected.startswith(self.original)
                        and (not require_complete_path or self.original.startswith(path_field))
                    ):
                        return
                raise _error(
                    f"Cannot verify existing installation binding: {exc}", self.path
                ) from exc
            except (OSError, ValueError) as exc:
                raise _error(
                    f"Cannot verify existing installation binding: {exc}", self.path
                ) from exc

    @staticmethod
    def _reservation(uff: Path) -> bytes:
        return InstallationState(origin_user_files=portable_path(uff)).model_dump_json().encode()

    def reserve(self, uff: Path, *, stage: Path | None = None) -> None:
        if self.state is not None:
            return
        raw = self._reservation(uff)
        if plain_bytes(self.path) != self.original:
            raise _error("Installation state changed; refusing to overwrite", self.path)
        if stage is None:
            _atomic_write(self.path, raw, retry=False)
        else:
            with stage.open("xb") as handle:
                if handle.write(raw) != len(raw):
                    raise OSError("Short write while staging the Origin profile binding")
                handle.flush()
                os.fsync(handle.fileno())
            if plain_bytes(stage) != raw:
                raise OSError("Could not verify the staged Origin profile binding")
            os.replace(stage, self.path)
        self.state = InstallationState.model_validate_json(raw)
        self.original = raw

    def save(self) -> None:
        assert self.state is not None
        if plain_bytes(self.path) != self.original:
            raise _error("Installation state changed; refusing to overwrite", self.path)
        raw = self.state.model_dump_json().encode("utf-8")
        _atomic_write(self.path, raw, retry=False)
        self.original = raw

    def remove(self) -> None:
        if plain_bytes(self.path) != self.original:
            raise _error("Installation state changed; refusing to remove", self.path)
        if self.original is not None:
            self.path.unlink()
            self.original = None
