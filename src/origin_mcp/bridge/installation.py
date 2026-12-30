"""Persistent per-Windows-user binding and uninstall receipts, outside the App refresh."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from origin_mcp.bridge.autostart import _atomic_write
from origin_mcp.paths import is_windows, to_local_path, to_origin_windows_path
from origin_mcp.protocol import ErrorCode, OriginMCPError

BINDING_FILE = ".origin-mcp-installation.json"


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
    def __init__(self, apps: Path, uff: Path | None) -> None:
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
            except (ValidationError, OSError, ValueError) as exc:
                raise _error(
                    f"Cannot verify existing installation binding: {exc}", self.path
                ) from exc

    def reserve(self, uff: Path) -> None:
        if self.state is not None:
            return
        self.state = InstallationState(origin_user_files=portable_path(uff))
        raw = self.state.model_dump_json().encode("utf-8")
        # Exclusive create prevents two first-time installers claiming different
        # profiles; a partial write fails closed rather than allowing rebinding.
        with self.path.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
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
