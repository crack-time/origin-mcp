"""Persistent per-Windows-user binding and uninstall receipts, outside the App refresh."""

from __future__ import annotations

import hashlib
import importlib
import os
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from origin_mcp.bridge.autostart import _atomic_write
from origin_mcp.paths import is_windows, to_local_path, to_origin_windows_path
from origin_mcp.protocol import ErrorCode, OriginMCPError

BINDING_FILE = ".origin-mcp-installation.json"
_INSTALL_LOCK = threading.Lock()


@contextmanager
def installation_lock(apps: Path) -> Iterator[None]:
    """Serialize refresh, binding and uninstall for the same Apps directory."""
    path = apps / ".origin-mcp-setup.lock"
    if plain_bytes(path) not in (None, b""):
        raise _error("Unexpected installer lock content", path)
    with _INSTALL_LOCK, path.open("ab") as handle:
        try:
            if os.name == "nt":
                msvcrt = importlib.import_module("msvcrt")
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, 1)
        except OSError as exc:
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                "The Origin MCP installation is busy. Retry the same command.",
                details={"path": str(path)},
            ) from exc
        yield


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
