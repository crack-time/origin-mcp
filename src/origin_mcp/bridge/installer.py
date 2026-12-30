"""Installer for the automatic Windows Origin Bridge runtime (no Gallery entry)."""

from __future__ import annotations

import codecs
import os
import shutil
import stat
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from xml.parsers import expat

from origin_mcp.bridge.autostart import _atomic_write, prepare_autostart
from origin_mcp.bridge.installation import Installation
from origin_mcp.bridge.wire import (
    BRIDGE_VERSION,
    DEFAULT_BRIDGE_PORT,
    validate_bridge_port,
)
from origin_mcp.paths import (
    ENV_APPS_DIR,
    _clear_readonly_tree,
    default_apps_dir,
    verify_origin_apps_dir,
)
from origin_mcp.protocol import ErrorCode, OriginMCPError

APP_NAME = "Origin MCP Bridge"
APP_PKG_ID = 98700
# Legacy two-app names cleaned up automatically on `--replace`
START_APP_NAME = "Origin MCP Bridge Start"
STOP_APP_NAME = "Origin MCP Bridge Stop"
_BRIDGE_MODULES = ("__init__.py", "wire.py", "runtime.py", "dispatcher.py", "ux.py", "server.py")


@dataclass(frozen=True)
class InstallResult:
    """Summary of an Origin bridge runtime installation."""

    apps_dir: Path
    app_dir: Path
    opx_list_path: Path | None
    removed_paths: list[Path] = field(default_factory=list)
    created_files: list[Path] = field(default_factory=list)
    auto_start: bool | None = None
    startup_event_path: Path | None = None
    app_refreshed: bool = True
    startup_event_retained: bool | None = None


BRIDGE_MANIFEST = "bridge.ini"


def _render_bridge_manifest() -> bytes:
    """Ownership/version marker, deliberately not an Origin App package.ini."""
    content = (
        "[Package]\r\n"
        f"ID={APP_PKG_ID}\r\n"
        f"Name={APP_NAME}\r\n"
        f"Version={BRIDGE_VERSION}\r\n"
        "Author=origin-mcp\r\n"
    )
    return content.encode("utf-16")


def _render_autostart_script(*, port: int) -> str:
    # The sole startup entry point; it runs silently on the Origin UI thread.
    return f'''# Origin user-profile startup hook; executed on Origin's UI thread.
from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import traceback
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))


def main() -> None:
    try:
        import origin_mcp_bridge.server as srv
        import origin_mcp_bridge.ux as ux
        import origin_mcp_bridge.wire as wire

        if not srv.claim_automatic_start():
            return
        active = srv.get_active_bridge()
        if active is not None and active.is_running:
            return
        pid = os.getpid()
        if (os.environ.get("ORIGIN_MCP_BRIDGE_HANDSHAKE") or "").strip():
            ux.append_bridge_log(
                "Automatic Bridge uses per-PID discovery; remove "
                "ORIGIN_MCP_BRIDGE_HANDSHAKE from Origin and the MCP client environment."
            )
        # Fixed legacy handshakes are intentionally not shared in auto mode.
        handshake = wire.default_bridge_instances_dir() / f"bridge-{{pid}}.json"
        info = srv.start_bridge(
            port=wire.validate_bridge_port(os.environ.get("ORIGIN_MCP_BRIDGE_PORT", "{port}")),
            handshake_path=handshake,
            automatic=True,
        )
        ux.append_bridge_log(
            f"Bridge automatically started (pid={{pid}}, port={{info['port']}})."
        )
    except Exception:
        # Never interrupt Origin's startup with a modal dialog or Script Window.
        with contextlib.suppress(Exception):
            temp = os.environ.get("ORIGIN_MCP_TEMP_DIR") or tempfile.gettempdir()
            path = Path(temp) / "origin-mcp" / "bridge.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as log:
                log.write(f"[pid={{os.getpid()}}] Auto-start error: {{traceback.format_exc()}}\\n")


if __name__ == "__main__":
    main()
'''


def _rewrite_bridge_imports(source: str) -> str:
    """Rewrite package imports so deployed bridge code is 100% self-contained in Origin."""
    return source.replace("from origin_mcp.bridge.", "from origin_mcp_bridge.")


def _remove_package_ranges(original: bytes, managed: set[int], count: int) -> bytes:
    """Delete verified direct Package elements without reserializing any other XML bytes."""
    if original.startswith((codecs.BOM_UTF16_LE, b"<\x00")):
        encoding = "utf-16-le"
    elif original.startswith((codecs.BOM_UTF16_BE, b"\x00<")):
        encoding = "utf-16-be"
    else:
        # ASCII markup occupies one byte in UTF-8 and other supported single-byte encodings.
        encoding = "ascii"
    opening = "<Package".encode(encoding)
    closing = "</Package".encode(encoding)
    delimiter = ">".encode(encoding)
    parser = expat.ParserCreate(namespace_separator="}")
    depth = 0
    index = 0
    start: int | None = None
    ranges: list[tuple[int, int]] = []

    def on_start(name: str, attrs: dict[str, str]) -> None:
        nonlocal depth, index, start
        if depth == 1 and name == "Package":
            if index in managed:
                start = parser.CurrentByteIndex
                if not original.startswith(opening, start):
                    raise ValueError("Cannot locate original Gallery package markup")
            index += 1
        depth += 1

    def on_end(name: str) -> None:
        nonlocal depth, start
        depth -= 1
        if depth != 1 or name != "Package" or start is None:
            return
        end_start = parser.CurrentByteIndex
        # An owned package contains an Author child, so it cannot be self-closing.
        if not original.startswith(closing, end_start):
            raise ValueError("Cannot locate original Gallery package closing markup")
        end = original.index(delimiter, end_start + len(closing)) + len(delimiter)
        ranges.append((start, end))
        start = None

    parser.StartElementHandler = on_start
    parser.EndElementHandler = on_end
    parser.Parse(original, True)
    if index != count or len(ranges) != len(managed):
        raise ValueError("Gallery package ranges do not match verified entries")
    updated = original
    for first, last in reversed(ranges):
        updated = updated[:first] + updated[last:]
    return updated


def remove_gallery_registration(apps_dir: Path, *, include_legacy: bool = False) -> Path | None:
    """Remove only origin-mcp Gallery registrations; never create or replay the registry."""
    opx = apps_dir / "OPXList.xml"
    try:
        info = opx.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise OriginMCPError(ErrorCode.PATH_STAGING_ERROR, "Unexpected OPXList.xml entry; retained")
    try:
        original = opx.read_bytes()
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
        root = ET.fromstring(original, parser=parser)
        if root.tag != "OriginStorage":
            raise ValueError("Unexpected OPXList.xml root")
        labels = {APP_NAME: APP_PKG_ID, START_APP_NAME: 98701, STOP_APP_NAME: 98702}
        managed: set[int] = set()
        packages = root.findall("Package")
        for index, package in enumerate(packages):
            label = package.get("Label", "")
            if label not in labels:
                continue
            if label != APP_NAME and not include_legacy:
                raise ValueError("Legacy Bridge registration remains; replace the old Bridge first")
            if (
                package.get("PkgID") != str(labels[label])
                or package.findtext("Package/Author") != "origin-mcp"
            ):
                raise ValueError(f"Cannot verify ownership of Gallery registration {label!r}")
            managed.add(index)
        if not managed:
            return opx
        updated = _remove_package_ranges(original, managed, len(packages))
        if opx.read_bytes() != original:
            raise ValueError("OPXList.xml changed; refusing to overwrite")
        _atomic_write(opx, updated, retry=False)
    except (OSError, ET.ParseError, expat.ExpatError, ValueError, UnicodeError) as exc:
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            f"Could not remove old Gallery registration: {exc}",
            details={"path": str(opx)},
            hint="Close Origin if needed, then retry; no stale XML is replayed.",
        ) from exc
    return opx


_WINDOWS_TRANSIENT_WINERRORS = frozenset({5, 32, 33})


def _remove_existing_path_with_retry(
    path: Path,
    *,
    retries: int = 5,
    retry_delay_s: float = 0.05,
) -> None:
    """Remove an existing bridge folder/file, clearing read-only bits and retrying brief locks."""
    attempts = max(1, retries)
    for attempt in range(attempts):
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError as exc:
            _clear_readonly_tree(path)
            if attempt >= attempts - 1:
                raise OriginMCPError(
                    ErrorCode.PATH_STAGING_ERROR,
                    f"Failed to remove existing Origin bridge path '{path}': {exc}",
                    details={"path": str(path)},
                    hint=(
                        "Stop Origin MCP Bridge or close Origin before re-running "
                        "install-bridge --replace."
                    ),
                ) from exc
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            if winerror in _WINDOWS_TRANSIENT_WINERRORS and attempt < attempts - 1:
                _clear_readonly_tree(path)
            else:
                raise OriginMCPError(
                    ErrorCode.PATH_STAGING_ERROR,
                    f"Failed to remove existing Origin bridge path '{path}': {exc}",
                    details={"path": str(path)},
                    hint=(
                        "Stop Origin MCP Bridge or close Origin before re-running "
                        "install-bridge --replace."
                    ),
                ) from exc
        time.sleep(retry_delay_s * (attempt + 1))


def revoke_bridge_autostart(origin_user_files: Path | None) -> tuple[Path, bool]:
    """Remove just the managed registration, independently of any App installation."""
    if origin_user_files is None:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "Specify Origin's User Files Folder with --origin-user-files for auto-start changes.",
            hint="In Origin's Script Window, enter %Y= to locate the User Files Folder.",
        )
    plan = prepare_autostart(origin_user_files, enabled=False)
    retained = plan.apply()
    return plan.event, retained


def install_bridge_apps(
    apps_dir: Path,
    *,
    replace: bool = False,
    port: int = DEFAULT_BRIDGE_PORT,
    handshake_path: str | None = None,
    auto_start: bool | None = None,
    origin_user_files: Path | None = None,
) -> InstallResult:
    """Install the automatic Bridge runtime and remove legacy Gallery registrations.

    When ``replace=True``, cleans up any existing ``Origin MCP Bridge`` folder as well as
    legacy ``Origin MCP Bridge Start`` / ``Origin MCP Bridge Stop`` folders and ``.opx`` files.
    """
    app_dir = apps_dir / APP_NAME
    if auto_start is False:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST, "Use uninstall-bridge to remove the Bridge installation."
        )
    if auto_start is True and origin_user_files is None:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "Specify Origin's User Files Folder with --origin-user-files for auto-start changes.",
            hint="In Origin's Script Window, enter %Y= to locate the User Files Folder.",
        )
    startup_plan = (
        prepare_autostart(origin_user_files, enabled=True)
        if auto_start is True and origin_user_files is not None
        else None
    )
    try:
        port = validate_bridge_port(port)
    except ValueError as exc:
        raise OriginMCPError(ErrorCode.INVALID_REQUEST, str(exc), details={"port": port}) from exc
    if handshake_path or (os.environ.get("ORIGIN_MCP_BRIDGE_HANDSHAKE") or "").strip():
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "Automatic Bridge requires per-PID discovery, not a fixed handshake.",
            hint="Remove --handshake and ORIGIN_MCP_BRIDGE_HANDSHAKE from the installer "
            "and MCP client configuration.",
        )
    if auto_start is True:
        confirmed_apps_dir = verify_origin_apps_dir(apps_dir)
        if (os.environ.get(ENV_APPS_DIR) or "").strip():
            verify_origin_apps_dir(default_apps_dir(), expected=confirmed_apps_dir)
        # Write to the same confirmed directory used by Origin, even if an
        # existing override was a filesystem alias of that directory.
        apps_dir = confirmed_apps_dir
        app_dir = apps_dir / APP_NAME
    try:
        installation = Installation(apps_dir, origin_user_files)
        if installation.state is not None and installation.state.stopped:
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                "An uninstall is incomplete; retry uninstall-bridge before installing.",
            )
    except OSError as exc:
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR, f"Cannot verify installation: {exc}"
        ) from exc
    apps_dir.mkdir(parents=True, exist_ok=True)
    candidates = [
        app_dir,
        apps_dir / f"{APP_NAME}.opx",
        apps_dir / START_APP_NAME,
        apps_dir / STOP_APP_NAME,
        apps_dir / f"{START_APP_NAME}.opx",
        apps_dir / f"{STOP_APP_NAME}.opx",
    ]

    existing = [p for p in candidates if p.exists()]
    if existing and not replace:
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            f"Origin bridge App files already exist in '{apps_dir}': "
            + ", ".join(p.name for p in existing),
            details={"existing": [str(p) for p in existing]},
            hint=(
                "Re-run with `replace=True` (or `origin-mcp install-bridge --replace`) "
                "to replace cleanly."
            ),
        )

    if auto_start is True and origin_user_files is not None:
        try:
            installation.reserve(origin_user_files)
        except OSError as exc:
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR, f"Cannot record Origin profile binding: {exc}"
            ) from exc
    opx_list_path = remove_gallery_registration(apps_dir, include_legacy=replace)

    removed: list[Path] = []
    if replace:
        for path in existing:
            _remove_existing_path_with_retry(path)
            removed.append(path)

    bridge_src_dir = Path(__file__).resolve().parent
    created: list[Path] = []

    def _write_bytes(path: Path, data: bytes) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        except OSError as exc:
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                f"Failed to write Origin bridge file '{path}': {exc}",
                details={"path": str(path)},
                hint=(
                    "Stop Origin MCP Bridge or close Origin before re-running "
                    "install-bridge --replace."
                ),
            ) from exc
        created.append(path)

    def _write_text(path: Path, text: str) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="")
        except OSError as exc:
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                f"Failed to write Origin bridge file '{path}': {exc}",
                details={"path": str(path)},
                hint=(
                    "Stop Origin MCP Bridge or close Origin before re-running "
                    "install-bridge --replace."
                ),
            ) from exc
        created.append(path)

    app_dir.mkdir(parents=True, exist_ok=True)
    _write_bytes(app_dir / BRIDGE_MANIFEST, _render_bridge_manifest())
    _write_text(
        app_dir / "autostart_bridge.py",
        _render_autostart_script(port=port),
    )

    pkg_dir = app_dir / "origin_mcp_bridge"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    for mod_name in _BRIDGE_MODULES:
        src_file = bridge_src_dir / mod_name
        rewritten = _rewrite_bridge_imports(src_file.read_text(encoding="utf-8"))
        _write_text(pkg_dir / mod_name, rewritten)

    if startup_plan is not None:
        startup_plan.apply()

    return InstallResult(
        apps_dir=apps_dir,
        app_dir=app_dir,
        opx_list_path=opx_list_path,
        removed_paths=removed,
        created_files=created,
        auto_start=auto_start,
        startup_event_path=startup_plan.event if startup_plan is not None else None,
    )
