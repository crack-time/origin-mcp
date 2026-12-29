"""WSL <-> Windows path translation, atomic staging context managers, and PNG inspection."""

from __future__ import annotations

import os
import platform
import re
import shutil
import struct
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from origin_mcp.protocol import ErrorCode, OriginMCPError

_WIN_DRIVE_RE = re.compile(r"^(?P<drive>[A-Za-z]):[\\/](?P<rest>.*)$")
_WSL_MNT_RE = re.compile(r"^/mnt/(?P<drive>[A-Za-z])(?:/(?P<rest>.*))?$")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SAFE_EXT_RE = re.compile(r"[^A-Za-z0-9]+")
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_EXCLUDED_WIN_USERS = frozenset({"Public", "Default", "Default User", "All Users", "desktop.ini"})

ENV_HANDSHAKE = "ORIGIN_MCP_BRIDGE_HANDSHAKE"
ENV_TEMP_DIR = "ORIGIN_MCP_TEMP_DIR"
ENV_APPS_DIR = "ORIGIN_MCP_APPS_DIR"
ENV_WIN_USER = "ORIGIN_MCP_WIN_USER"


@dataclass(frozen=True)
class StagedFile:
    """Metadata for a file staged into a Windows-accessible temporary directory."""

    source_path: Path
    staged_wsl_path: Path
    staged_windows_path: str
    staging_dir: Path


@dataclass(frozen=True)
class StagedDirectory:
    """Metadata for a Windows-accessible temporary directory used for exports/previews."""

    wsl_path: Path
    windows_path: str


def is_wsl() -> bool:
    """Return True when running inside Windows Subsystem for Linux."""
    if os.environ.get("WSL_DISTRO_NAME") or os.environ.get("WSL_INTEROP"):
        return True
    if platform.system().lower() != "linux":
        return False
    try:
        version_text = Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False
    return "microsoft" in version_text or "wsl" in version_text


def is_windows_path(path: str) -> bool:
    """Return True if *path* is already a Windows drive or UNC path."""
    return bool(_WIN_DRIVE_RE.match(path)) or path.startswith("\\\\")


def detect_windows_user(*, users_root: Path = Path("/mnt/c/Users")) -> str | None:
    """Best-effort detection of the Windows username from WSL or Windows."""
    override = os.environ.get(ENV_WIN_USER)
    if override:
        return override

    if os.name == "nt":
        return os.environ.get("USERNAME") or Path.home().name

    if not users_root.is_dir():
        return None

    linux_user = os.environ.get("USER") or os.environ.get("LOGNAME")
    if linux_user and (users_root / linux_user / "AppData" / "Local").is_dir():
        return linux_user

    candidates: list[str] = []
    try:
        for entry in sorted(users_root.iterdir(), key=lambda p: p.name.lower()):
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
    """Convert a WSL POSIX path to a Windows path.

    Handles:
    - Already-Windows paths (`C:\\...`, `\\\\server\\share\\...`) returned normalized.
    - Relative POSIX paths resolved via ``os.path.abspath`` before matching `/mnt/<drive>/...`.
    - `/mnt/<drive>/...` pure-Python conversion (reliable offline & fast).
    - `wslpath -w` when available for distro-internal paths (`\\\\wsl.localhost\\...`).
    """
    raw = str(path)
    if not raw:
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            "Cannot convert an empty path to a Windows path.",
        )

    if is_windows_path(raw):
        return str(PureWindowsPath(raw))

    if os.name == "nt":
        return str(Path(raw).resolve())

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


def windows_to_wsl_path(path: str, *, use_wslpath: bool = True) -> Path:
    """Convert a Windows drive path (`C:\\...`) to a WSL `/mnt/<drive>/...` Path."""
    raw = path.strip()
    if not raw:
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            "Cannot convert an empty Windows path to a WSL path.",
        )

    if os.name == "nt":
        return Path(raw)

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


def default_windows_temp_dir() -> Path:
    """Return a Windows-accessible Temp directory path (as seen from the current OS)."""
    override = os.environ.get(ENV_TEMP_DIR)
    if override:
        return windows_to_wsl_path(override) if is_windows_path(override) else Path(override)

    if os.name == "nt":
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
        return windows_to_wsl_path(override) if is_windows_path(override) else Path(override)
    return default_windows_temp_dir() / "origin-mcp" / "bridge.json"


def default_apps_dir() -> Path:
    """Return the default OriginLab Apps directory."""
    override = os.environ.get(ENV_APPS_DIR)
    if override:
        return windows_to_wsl_path(override) if is_windows_path(override) else Path(override)

    if os.name == "nt":
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            return Path(local_appdata) / "OriginLab" / "Apps"
        return Path.home() / "AppData" / "Local" / "OriginLab" / "Apps"

    win_user = detect_windows_user()
    if win_user:
        return Path(f"/mnt/c/Users/{win_user}/AppData/Local/OriginLab/Apps")

    return Path.home() / ".origin-mcp" / "Apps"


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


@contextmanager
def stage_file_for_origin(
    source_path: str | Path,
    *,
    staging_root: Path | None = None,
    filename: str | None = None,
    use_wslpath: bool = True,
) -> Iterator[StagedFile]:
    """Copy *source_path* into an isolated Windows-accessible staging dir and always clean up.

    Accepts either a POSIX path or a Windows path (converted automatically on WSL).
    Cleanup runs unconditionally in ``finally``, even if the caller raises an error.
    """
    raw = str(source_path)
    resolved_source = windows_to_wsl_path(raw) if is_windows_path(raw) else Path(raw)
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
        shutil.rmtree(staging_dir, ignore_errors=True)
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
        shutil.rmtree(staging_dir, ignore_errors=True)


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
        shutil.rmtree(staging_dir, ignore_errors=True)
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
        shutil.rmtree(staging_dir, ignore_errors=True)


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
