"""Cross-platform (Win-to-Win & WSL-to-Win) path translation, staging, and PNG inspection."""

from __future__ import annotations

import contextlib
import ctypes
import logging
import ntpath
import os
import platform
import re
import shutil
import stat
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
from typing import Any, Literal

from origin_mcp.protocol import ErrorCode, OriginMCPError

logger = logging.getLogger(__name__)

RuntimeMode = Literal["win-to-win", "wsl-to-win", "other"]

_WIN_DRIVE_RE = re.compile(r"^(?P<drive>[A-Za-z]):[\\/](?P<rest>.*)$")
_WIN_DRIVE_ONLY_RE = re.compile(r"^[A-Za-z]:$")
_WSL_MNT_RE = re.compile(r"^/mnt/(?P<drive>[A-Za-z])(?:/(?P<rest>.*))?$")
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SAFE_EXT_RE = re.compile(r"[^A-Za-z0-9]+")
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_EXCLUDED_WIN_USERS = frozenset({"Public", "Default", "Default User", "All Users", "desktop.ini"})
_WINDOWS_TRANSIENT_WINERRORS = frozenset({5, 32, 33})
_WINDOWS_RESERVED_STEMS = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)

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


def _is_forward_unc(path: str) -> bool:
    """Return True if *path* is a forward-slash UNC path (``//server/share``), not ``///...``."""
    return path.startswith("//") and not path.startswith("///")


def _path_from_env_value(value: str) -> Path:
    """Convert an environment-variable path into a local ``Path`` for the current host."""
    cleaned = value.strip()
    if _WIN_DRIVE_ONLY_RE.match(cleaned):
        cleaned = f"{cleaned}\\"
    if is_windows():
        if is_windows_path(cleaned) or _is_forward_unc(cleaned):
            return Path(ntpath.normpath(cleaned))
        return Path(cleaned)
    return windows_to_wsl_path(cleaned) if is_windows_path(cleaned) else Path(cleaned)


def _to_windows_short_path(path_str: str, *, kernel32: Any | None = None) -> str:
    """Convert an existing non-ASCII Windows path to its 8.3 ASCII short path if available.

    Returns *path_str* unchanged if already ASCII, not on Windows (without injected *kernel32*),
    or if 8.3 short name generation is disabled on the target volume.
    """
    if path_str.isascii():
        return path_str

    k32 = kernel32
    if k32 is None:
        if not is_windows():
            return path_str
        win_dll = getattr(ctypes, "WinDLL", None)
        if win_dll is None:
            return path_str
        try:
            k32 = win_dll("kernel32", use_last_error=True)
        except OSError:
            return path_str

    try:
        k32.GetShortPathNameW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
        k32.GetShortPathNameW.restype = ctypes.c_uint32
        needed = int(k32.GetShortPathNameW(path_str, None, 0))
        if needed <= 0:
            return path_str
        buf = ctypes.create_unicode_buffer(needed + 1)
        written = int(k32.GetShortPathNameW(path_str, buf, len(buf)))
        if 0 < written < len(buf) and buf.value and buf.value.isascii():
            return buf.value
    except Exception:
        return path_str
    return path_str


def detect_windows_user(*, users_root: Path | None = None) -> str | None:
    """Best-effort detection of the Windows username from Windows or WSL."""
    override = (os.environ.get(ENV_WIN_USER) or "").strip()
    if override:
        return override

    if is_windows():
        username = (os.environ.get("USERNAME") or "").strip()
        if username:
            return username
        userprofile = (os.environ.get("USERPROFILE") or "").strip()
        if userprofile:
            profile_name = PureWindowsPath(userprofile).name
            if profile_name:
                return profile_name
        home_name = Path.home().name
        return home_name or None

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
    raw = str(path).strip()
    if not raw:
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            "Cannot convert an empty path to a Windows path.",
        )

    if is_windows():
        if is_windows_path(raw) or _is_forward_unc(raw):
            return ntpath.normpath(raw)
        candidate = raw.replace("\\", "/") if os.sep == "/" else raw
        resolved = os.path.abspath(candidate)
        if is_windows_path(resolved) or _is_forward_unc(resolved):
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
        if is_windows_path(raw) or _is_forward_unc(raw):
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


def _resolve_windows_env_temp_dir() -> Path:
    """Resolve native Windows temp dir identically to ``bridge/wire.py`` and ``bridge/ux.py``.

    Checks ``TEMP`` and ``TMP`` only when the candidate is an existing directory, then falls
    back to ``Path(tempfile.gettempdir())``.
    """
    for var in ("TEMP", "TMP"):
        raw = (os.environ.get(var) or "").strip()
        if not raw:
            continue
        candidate = _path_from_env_value(raw)
        with contextlib.suppress(OSError):
            if candidate.is_dir():
                return candidate
    return Path(tempfile.gettempdir())


def default_windows_temp_dir() -> Path:
    """Return a Windows-accessible Temp directory path (as seen from the current OS)."""
    override = (os.environ.get(ENV_TEMP_DIR) or "").strip()
    if override:
        return _path_from_env_value(override)

    if is_windows():
        return _resolve_windows_env_temp_dir()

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


def explicit_handshake_path() -> Path | None:
    """Return the explicitly pinned handshake path from ``ORIGIN_MCP_BRIDGE_HANDSHAKE``, if set."""
    override = (os.environ.get(ENV_HANDSHAKE) or "").strip()
    if override:
        return _path_from_env_value(override)
    return None


def default_instances_dir() -> Path:
    """Return the per-PID multi-instance bridge registry directory."""
    return default_windows_temp_dir() / "origin-mcp" / "instances"


def default_handshake_path() -> Path:
    """Return the explicit or legacy single-file handshake JSON path (`bridge.json`)."""
    explicit = explicit_handshake_path()
    if explicit is not None:
        return explicit
    return default_windows_temp_dir() / "origin-mcp" / "bridge.json"


def origin_profile_apps_dir() -> Path:
    """Resolve Origin's actual per-Windows-user %@A directory, ignoring installer overrides.

    OriginLab places Apps under LocalApplicationData. In WSL use Windows'
    own known-folder lookup, not a guessed Linux/Windows account name.
    """
    if is_windows():
        # Use the Windows known-folder API rather than a potentially stale or
        # overridden LOCALAPPDATA environment variable in the MCP process.
        try:
            win_dll = getattr(ctypes, "WinDLL", None)
            if win_dll is None:
                raise OSError("Windows ctypes loader unavailable")
            shell32 = win_dll("shell32", use_last_error=True)
            get_folder = shell32.SHGetFolderPathW
            get_folder.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_wchar_p,
            ]
            get_folder.restype = ctypes.c_long
            buf = ctypes.create_unicode_buffer(260)
            # CSIDL_LOCAL_APPDATA, SHGFP_TYPE_CURRENT.
            if get_folder(None, 0x001C, None, 0, buf) == 0 and is_windows_path(buf.value):
                return Path(buf.value) / "OriginLab" / "Apps"
        except (AttributeError, OSError):
            pass
    elif is_wsl():
        # Explicit UTF-8 output survives non-ASCII Windows account/profile paths.
        command = (
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
            "[Environment]::GetFolderPath('LocalApplicationData')"
        )
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                capture_output=True,
                encoding="utf-8",
                timeout=10,
                check=True,
            )
            local = proc.stdout.strip()
            if is_windows_path(local):
                return to_local_path(local) / "OriginLab" / "Apps"
        except (OSError, UnicodeError, subprocess.SubprocessError):
            pass
    raise OriginMCPError(
        ErrorCode.PATH_STAGING_ERROR,
        "Cannot verify Origin's Windows LocalApplicationData Apps directory for auto-start.",
        hint="Run the installer as the Windows user who runs Origin (native Windows or WSL).",
    )


def verify_origin_apps_dir(apps_dir: Path, *, expected: Path | None = None) -> Path:
    """Validate and return the confirmed Origin %@A directory for actual installation."""
    expected = origin_profile_apps_dir() if expected is None else expected
    actual = apps_dir.resolve()
    wanted = expected.resolve()
    actual_exists, wanted_exists = actual.exists(), wanted.exists()
    same = False
    if actual_exists and wanted_exists:
        # Path equality alone is case-insensitive on Windows, even where the
        # underlying directory is case-sensitive. Use filesystem identity.
        with contextlib.suppress(OSError):
            same = actual.samefile(wanted)
    elif not actual_exists and not wanted_exists:
        # No identity can yet be checked. Require exact resolved spelling and
        # never silently create a case-alias directory different from %@A.
        same = str(actual) == str(wanted)
    if not same:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "Auto-start requires the target Origin user's actual Apps directory.",
            details={"requested_apps_dir": str(apps_dir), "origin_apps_dir": str(expected)},
            hint="Remove the --apps-dir / ORIGIN_MCP_APPS_DIR override or use the directory "
            "reported by Origin's %@A= command.",
        )
    return wanted


def default_apps_dir() -> Path:
    """Return the default OriginLab Apps directory."""
    override = (os.environ.get(ENV_APPS_DIR) or "").strip()
    if override:
        return _path_from_env_value(override)

    if is_windows():
        local_appdata = (os.environ.get("LOCALAPPDATA") or "").strip()
        if local_appdata:
            return _path_from_env_value(local_appdata) / "OriginLab" / "Apps"
        userprofile = (os.environ.get("USERPROFILE") or "").strip()
        if userprofile:
            return _path_from_env_value(userprofile) / "AppData" / "Local" / "OriginLab" / "Apps"
        return Path.home() / "AppData" / "Local" / "OriginLab" / "Apps"

    win_user = detect_windows_user()
    if win_user:
        return Path(f"/mnt/c/Users/{win_user}/AppData/Local/OriginLab/Apps")

    return Path.home() / ".origin-mcp" / "Apps"


def default_preview_dir() -> Path:
    """Return the cross-platform default directory for rendered preview PNGs."""
    override = (os.environ.get(ENV_PREVIEW_DIR) or "").strip()
    if override:
        return _path_from_env_value(override)

    if is_windows():
        return default_windows_temp_dir() / "origin-mcp-previews"

    return Path(tempfile.gettempdir()) / "origin-mcp-previews"


def _safe_filename(name: str, *, default_ext: str = "dat") -> str:
    """Sanitize a filename while preserving its extension even for pure non-ASCII stems.

    Also guards Windows reserved device names (``CON``, ``PRN``, ``AUX``, ``NUL``,
    ``COM1``–``COM9``, ``LPT1``–``LPT9``).

    Examples:
    - ``"电输运.csv"`` -> ``"staged_file.csv"``
    - ``"Fe DOS (0V).csv"`` -> ``"Fe_DOS_0V.csv"``
    - ``"CON.csv"`` -> ``"staged_CON.csv"``
    - ``"../../evil/Graph1.png"`` -> ``"Graph1.png"``
    """
    base = Path(name.replace("\\", "/")).name
    p = Path(base)
    raw_stem = p.stem if p.suffix else base
    stem = _SAFE_NAME_RE.sub("_", raw_stem).strip("._") or "staged_file"
    if stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED_STEMS:
        stem = f"staged_{stem}"
    ext = _SAFE_EXT_RE.sub("", p.suffix.lstrip("."))
    if ext:
        return f"{stem}.{ext}"
    return f"{stem}.{default_ext}" if default_ext else stem


def _clear_readonly_tree(path: Path) -> None:
    """Clear read-only attributes across *path* so Windows ``shutil.rmtree`` can delete it."""
    with contextlib.suppress(OSError):
        if path.is_dir():
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        elif path.exists():
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
            return

    for dirpath, dirnames, filenames in os.walk(path, topdown=True):
        for dname in dirnames:
            with contextlib.suppress(OSError):
                os.chmod(
                    os.path.join(dirpath, dname),
                    stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC,
                )
        for fname in filenames:
            with contextlib.suppress(OSError):
                os.chmod(os.path.join(dirpath, fname), stat.S_IWRITE | stat.S_IREAD)


def _cleanup_staging_dir(
    path: Path,
    *,
    retries: int = 5,
    retry_delay_s: float = 0.05,
) -> None:
    """Remove a staging directory, clearing read-only bits and retrying Windows file locks.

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
            _clear_readonly_tree(path)
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror in _WINDOWS_TRANSIENT_WINERRORS:
                last_exc = exc
                _clear_readonly_tree(path)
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

    Uses ``shutil.copyfile`` so read-only source files do not pass ``FILE_ATTRIBUTE_READONLY``
    to staged copies. Accepts either a POSIX path or a Windows path (converted automatically
    on WSL, resolved natively on Windows). Cleanup runs unconditionally in ``finally``.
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
        shutil.copyfile(resolved_source, staged_wsl_path)
        try:
            staged_win_path = wsl_to_windows_path(staged_wsl_path, use_wslpath=use_wslpath)
        except OriginMCPError:
            if staging_root is not None and not is_wsl():
                staged_win_path = str(staged_wsl_path)
            else:
                raise
        if is_windows() and not staged_win_path.isascii():
            staged_win_path = _to_windows_short_path(staged_win_path)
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
        if is_windows() and not win_path.isascii():
            win_path = _to_windows_short_path(win_path)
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
