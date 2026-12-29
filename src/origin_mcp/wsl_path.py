"""Cross-platform (Win-to-Win & WSL-to-Win) path translation, staging, and PNG inspection."""

from __future__ import annotations

import logging
import ntpath
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Literal

from origin_mcp.protocol import ErrorCode, OriginMCPError

logger = logging.getLogger(__name__)

RuntimeMode = Literal["win-to-win", "wsl-to-win", "other"]

_WIN_DRIVE_RE = re.compile(r"^(?P<drive>[A-Za-z]):[\\/](?P<rest>.*)$")
_WSL_MNT_RE = re.compile(r"^/mnt/(?P<drive>[A-Za-z])(?:/(?P<rest>.*))?$")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SAFE_EXT_RE = re.compile(r"[^A-Za-z0-9]+")
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_EXCLUDED_WIN_USERS = frozenset({"Public", "Default", "Default User", "All Users", "desktop.ini"})
_WINDOWS_TRANSIENT_WINERRORS = frozenset({5, 32, 33})

ENV_HANDSHAKE = "ORIGIN_MCP_BRIDGE_HANDSHAKE"
ENV_TEMP_DIR = "ORIGIN_MCP_TEMP_DIR"
ENV_APPS_DIR = "ORIGIN_MCP_APPS_DIR"
ENV_WIN_USER = "ORIGIN_MCP_WIN_USER"
ENV_PREVIEW_DIR = "ORIGIN_MCP_PREVIEW_DIR"


@dataclass(frozen=True)
class StagedFile:
    """Metadata for a file staged into a Windows-accessible temporary directory."""

    source_path: Path
    staged_wsl_path: Path
    staged_windows_path: str
    staging_dir: Path

    @property
    def staged_local_path(self) -> Path:
        """Local filesystem path to the staged file (alias for ``staged_wsl_path``)."""
        return self.staged_wsl_path


@dataclass(frozen=True)
class StagedDirectory:
    """Metadata for a Windows-accessible temporary directory used for exports/previews."""

    wsl_path: Path
    windows_path: str

    @property
    def local_path(self) -> Path:
        """Local filesystem path to the staging directory (alias for ``wsl_path``)."""
        return self.wsl_path


def is_windows() -> bool:
    """Return True when running natively on Windows."""
    return sys.platform == "win32" or os.name == "nt"


def is_wsl() -> bool:
    """Return True when running inside Windows Subsystem for Linux."""
    if is_windows():
        return False
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    if platform.system().lower() != "linux":
        return False
    try:
        version_text = Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False
    return "microsoft" in version_text or "wsl" in version_text


def detect_runtime_mode() -> RuntimeMode:
    """Detect whether origin-mcp is running in ``win-to-win``, ``wsl-to-win``, or ``other``."""
    if is_windows():
        return "win-to-win"
    if is_wsl():
        return "wsl-to-win"
    return "other"


def is_windows_path(path: str) -> bool:
    """Return True if *path* is already a Windows drive or UNC path."""
    return bool(_WIN_DRIVE_RE.match(path)) or path.startswith("\\\\")


def _path_from_env_value(value: str) -> Path:
    """Convert an environment-variable path into a local ``Path`` for the current host."""
    if is_windows():
        if is_windows_path(value) or value.startswith("//"):
            return Path(ntpath.normpath(value))
        return Path(value)
    return windows_to_wsl_path(value) if is_windows_path(value) else Path(value)


def detect_windows_user(*, users_root: Path | None = None) -> str | None:
    """Best-effort detection of the Windows username from Windows or WSL."""
    override = os.environ.get(ENV_WIN_USER)
    if override:
        return override

    if is_windows():
        username = os.environ.get("USERNAME")
        if username:
            return username
        userprofile = os.environ.get("USERPROFILE")
        if userprofile:
            return PureWindowsPath(userprofile).name or Path(userprofile).name
        return Path.home().name

    root = users_root if users_root is not None else Path("/mnt/c/Users")
    if not root.is_dir():
        return None

    linux_user = os.environ.get("USER") or os.environ.get("LOGNAME")
    if linux_user and (root / linux_user / "AppData" / "Local").is_dir():
        return linux_user

    candidates: list[str] = []
    try:
        for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if entry.name in _EXCLUDED_WIN_USERS or not entry.is_dir():
                continue
            if (entry / "AppData" / "Local").is_dir():
                candidates.append(entry.name)
    except OSError:
        return None

    return candidates[0] if candidates else None


def _run_wslpath(flag: str, value: str) -> str | None:
    """Run `wslpath` if available; return None on failure."""
    if shutil.which("wslpath") is None:
        return None
    try:
        proc = subprocess.run(
            ["wslpath", flag, value],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    result = proc.stdout.strip()
    return result or None


def wsl_to_windows_path(path: str | Path, *, use_wslpath: bool = True) -> str:
    """Convert a local (Windows or WSL POSIX) path to a canonical Windows path for Origin.

    Handles:
    - Native Windows (`win-to-win`): resolves drive/UNC/relative paths directly without ever
      calling ``wslpath`` or matching ``/mnt/<drive>``.
    - Already-Windows paths (`C:\\...`, `C:/...`, `\\\\server\\share\\...`) returned normalized.
    - Relative POSIX paths resolved via ``os.path.abspath`` before matching `/mnt/<drive>/...`.
    - `/mnt/<drive>/...` pure-Python conversion (reliable offline & fast).
    - `wslpath -w` on WSL when available for distro-internal paths (`\\\\wsl.localhost\\...`).
    """
    raw = str(path)
    if not raw:
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            "Cannot convert an empty path to a Windows path.",
        )

    if is_windows():
        if is_windows_path(raw) or raw.startswith("//"):
            return ntpath.normpath(raw)
        candidate = raw.replace("\\", "/") if os.sep == "/" else raw
        resolved = os.path.abspath(candidate)
        if is_windows_path(resolved) or resolved.startswith("//"):
            return ntpath.normpath(resolved)
        return resolved

    if is_windows_path(raw):
        return ntpath.normpath(raw)

    # Resolve relative POSIX paths so relative paths inside /mnt/<drive> match _WSL_MNT_RE.
    normalized = os.path.abspath(raw)
    mnt_match = _WSL_MNT_RE.match(normalized)
    if mnt_match is not None:
        drive = mnt_match.group("drive").upper()
        rest = (mnt_match.group("rest") or "").replace("/", "\\")
        return f"{drive}:\\{rest}" if rest else f"{drive}:\\"

    if use_wslpath:
        converted = _run_wslpath("-w", normalized)
        if converted is not None:
            return converted

    raise OriginMCPError(
        ErrorCode.PATH_STAGING_ERROR,
        f"Cannot translate POSIX path '{raw}' to a Windows path outside /mnt/<drive>.",
        details={"path": raw},
        hint="Stage the file into the Windows Temp staging directory before passing it to Origin.",
    )


def windows_to_wsl_path(path: str | Path, *, use_wslpath: bool = True) -> Path:
    """Convert a Windows path (`C:\\...`) to a local filesystem ``Path`` (native on Windows,
    ``/mnt/<drive>/...`` on WSL).
    """
    raw = str(path).strip()
    if not raw:
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            "Cannot convert an empty Windows path to a local path.",
        )

    if is_windows():
        if is_windows_path(raw) or raw.startswith("//"):
            return Path(ntpath.normpath(raw))
        candidate = raw.replace("\\", "/") if os.sep == "/" else raw
        return Path(os.path.abspath(candidate))

    match = _WIN_DRIVE_RE.match(raw)
    if match is not None:
        drive = match.group("drive").lower()
        rest = match.group("rest").replace("\\", "/").lstrip("/")
        return Path(f"/mnt/{drive}/{rest}") if rest else Path(f"/mnt/{drive}")

    if raw.startswith("/"):
        return Path(raw)

    if use_wslpath:
        converted = _run_wslpath("-u", raw)
        if converted is not None:
            return Path(converted)

    raise OriginMCPError(
        ErrorCode.PATH_STAGING_ERROR,
        f"Cannot translate Windows path '{raw}' to a WSL POSIX path.",
        details={"path": raw},
    )


def to_origin_windows_path(path: str | Path, *, use_wslpath: bool = True) -> str:
    """Translate a local path (Windows or WSL) into a canonical Windows path for Origin."""
    return wsl_to_windows_path(path, use_wslpath=use_wslpath)


def to_local_path(path: str | Path, *, use_wslpath: bool = True) -> Path:
    """Translate an Origin/Windows path into a local filesystem ``Path`` for this host."""
    return windows_to_wsl_path(path, use_wslpath=use_wslpath)


def default_windows_temp_dir() -> Path:
    """Return a Windows-accessible Temp directory path (as seen from the current OS)."""
    override = os.environ.get(ENV_TEMP_DIR)
    if override:
        return _path_from_env_value(override)

    if is_windows():
        for var in ("TEMP", "TMP"):
            val = os.environ.get(var)
            if val:
                return _path_from_env_value(val)
        return Path(tempfile.gettempdir())

    if is_wsl():
        win_user = detect_windows_user()
        if win_user:
            candidate = Path(f"/mnt/c/Users/{win_user}/AppData/Local/Temp")
            if candidate.is_dir():
                return candidate
        fallback_win = Path("/mnt/c/Windows/Temp")
        if fallback_win.is_dir():
            return fallback_win

    return Path(tempfile.gettempdir())


def default_handshake_path() -> Path:
    """Return the default handshake JSON path (`bridge.json`)."""
    override = os.environ.get(ENV_HANDSHAKE)
    if override:
        return _path_from_env_value(override)
    return default_windows_temp_dir() / "origin-mcp" / "bridge.json"


def default_apps_dir() -> Path:
    """Return the default OriginLab Apps directory."""
    override = os.environ.get(ENV_APPS_DIR)
    if override:
        return _path_from_env_value(override)

    if is_windows():
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            return _path_from_env_value(local_appdata) / "OriginLab" / "Apps"
        userprofile = os.environ.get("USERPROFILE")
        if userprofile:
            return _path_from_env_value(userprofile) / "AppData" / "Local" / "OriginLab" / "Apps"
        return Path.home() / "AppData" / "Local" / "OriginLab" / "Apps"

    win_user = detect_windows_user()
    if win_user:
        return Path(f"/mnt/c/Users/{win_user}/AppData/Local/OriginLab/Apps")

    return Path.home() / ".origin-mcp" / "Apps"


def default_preview_dir() -> Path:
    """Return the cross-platform default directory for rendered preview PNGs."""
    override = os.environ.get(ENV_PREVIEW_DIR)
    if override:
        return _path_from_env_value(override)

    if is_windows():
        for var in ("TEMP", "TMP"):
            val = os.environ.get(var)
            if val:
                return _path_from_env_value(val) / "origin-mcp-previews"
        return Path(tempfile.gettempdir()) / "origin-mcp-previews"

    return Path(tempfile.gettempdir()) / "origin-mcp-previews"


def _safe_filename(name: str, *, default_ext: str = "dat") -> str:
    """Sanitize a filename while preserving its extension even for pure non-ASCII stems.

    Examples:
    - ``"电输运.csv"`` -> ``"staged_file.csv"``
    - ``"Fe DOS (0V).csv"`` -> ``"Fe_DOS_0V.csv"``
    - ``"../../evil/Graph1.png"`` -> ``"Graph1.png"``
    """
    base = Path(name.replace("\\", "/")).name
    p = Path(base)
    raw_stem = p.stem if p.suffix else base
    stem = _SAFE_NAME_RE.sub("_", raw_stem).strip("._") or "staged_file"
    ext = _SAFE_EXT_RE.sub("", p.suffix.lstrip("."))
    if ext:
        return f"{stem}.{ext}"
    return f"{stem}.{default_ext}" if default_ext else stem


def _cleanup_staging_dir(
    path: Path,
    *,
    retries: int = 5,
    retry_delay_s: float = 0.05,
) -> None:
    """Remove a staging directory, retrying brief Windows file-lock PermissionErrors.

    Never raises out of ``finally`` so transient antivirus or Origin file-handle release
    delays cannot mask the actual MCP tool result.
    """
    if not path.exists():
        return

    attempts = max(1, retries)
    last_exc: OSError | None = None
    for attempt in range(attempts):
        try:
            shutil.rmtree(path, ignore_errors=False)
            return
        except FileNotFoundError:
            return
        except PermissionError as exc:
            last_exc = exc
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror in _WINDOWS_TRANSIENT_WINERRORS:
                last_exc = exc
            else:
                logger.warning("Failed to remove staging directory '%s': %s", path, exc)
                shutil.rmtree(path, ignore_errors=True)
                return

        if attempt < attempts - 1:
            time.sleep(retry_delay_s * (attempt + 1))

    if last_exc is not None:
        logger.warning(
            "Staging directory '%s' remained locked after %d cleanup attempts: %s",
            path,
            attempts,
            last_exc,
        )
        shutil.rmtree(path, ignore_errors=True)


@contextmanager
def stage_file_for_origin(
    source_path: str | Path,
    *,
    staging_root: Path | None = None,
    filename: str | None = None,
    use_wslpath: bool = True,
) -> Iterator[StagedFile]:
    """Copy *source_path* into an isolated Windows-accessible staging dir and always clean up.

    Accepts either a POSIX path or a Windows path (converted automatically on WSL, resolved
    natively on Windows). Cleanup runs unconditionally in ``finally``, even if the caller raises.
    """
    raw = str(source_path)
    resolved_source = to_local_path(raw) if (is_windows() or is_windows_path(raw)) else Path(raw)
    if not resolved_source.is_file():
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            f"Source file does not exist or is not a regular file: {resolved_source}",
            details={"source_path": str(resolved_source)},
        )

    root = (
        staging_root
        if staging_root is not None
        else default_windows_temp_dir() / "origin-mcp-staging"
    )
    staging_dir = root / uuid.uuid4().hex
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
        target_name = _safe_filename(filename or resolved_source.name)
        staged_wsl_path = staging_dir / target_name
        shutil.copy2(resolved_source, staged_wsl_path)
        try:
            staged_win_path = wsl_to_windows_path(staged_wsl_path, use_wslpath=use_wslpath)
        except OriginMCPError:
            if staging_root is not None and not is_wsl():
                staged_win_path = str(staged_wsl_path)
            else:
                raise
    except Exception as exc:
        _cleanup_staging_dir(staging_dir)
        if isinstance(exc, OriginMCPError):
            raise
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            f"Failed to stage '{resolved_source}' into '{staging_dir}': {exc}",
            details={"source_path": str(resolved_source), "staging_dir": str(staging_dir)},
        ) from exc

    staged = StagedFile(
        source_path=resolved_source,
        staged_wsl_path=staged_wsl_path,
        staged_windows_path=staged_win_path,
        staging_dir=staging_dir,
    )
    try:
        yield staged
    finally:
        _cleanup_staging_dir(staging_dir)


@contextmanager
def stage_output_dir(
    *,
    staging_root: Path | None = None,
    use_wslpath: bool = True,
) -> Iterator[StagedDirectory]:
    """Create a Windows-accessible temporary directory for Origin exports and always clean up."""
    root = (
        staging_root
        if staging_root is not None
        else default_windows_temp_dir() / "origin-mcp-staging"
    )
    staging_dir = root / uuid.uuid4().hex
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
        try:
            win_path = wsl_to_windows_path(staging_dir, use_wslpath=use_wslpath)
        except OriginMCPError:
            if staging_root is not None and not is_wsl():
                win_path = str(staging_dir)
            else:
                raise
    except Exception as exc:
        _cleanup_staging_dir(staging_dir)
        if isinstance(exc, OriginMCPError):
            raise
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            f"Failed to create staging output directory '{staging_dir}': {exc}",
        ) from exc

    # Strip trailing backslash because Origin `expGraph` rejects trailing `\` in `path:=`.
    win_path_clean = win_path.rstrip("\\") if len(win_path) > 3 else win_path
    try:
        yield StagedDirectory(wsl_path=staging_dir, windows_path=win_path_clean)
    finally:
        _cleanup_staging_dir(staging_dir)


def read_png_dimensions(path: Path) -> tuple[int, int]:
    """Read (width, height) in pixels directly from a PNG file's IHDR header."""
    try:
        header = path.read_bytes()[:24]
    except OSError as exc:
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            f"Cannot read exported PNG file '{path}': {exc}",
            details={"path": str(path)},
        ) from exc

    if len(header) < 24 or header[:8] != _PNG_SIGNATURE or header[12:16] != b"IHDR":
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            f"File '{path}' is not a valid PNG image.",
            details={"path": str(path)},
        )
    width, height = struct.unpack(">II", header[16:24])
    return int(width), int(height)
