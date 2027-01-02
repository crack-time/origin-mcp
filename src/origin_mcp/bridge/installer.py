"""Installer for the automatic Windows Origin Bridge runtime (no Gallery entry)."""

from __future__ import annotations

import base64
import codecs
import configparser
import contextlib
import hashlib
import os
import re
import shutil
import stat
import tempfile
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from xml.parsers import expat

from origin_mcp.bridge.autostart import _atomic_write, prepare_autostart
from origin_mcp.bridge.installation import Installation, installation_lock, plain_bytes
from origin_mcp.bridge.wire import (
    BRIDGE_VERSION,
    DEFAULT_BRIDGE_PORT,
    replace_file_with_retry,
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


def _render_bridge_manifest(port: int) -> bytes:
    """Ownership/version marker, deliberately not an Origin App package.ini."""
    content = (
        "[Package]\r\n"
        f"ID={APP_PKG_ID}\r\n"
        f"Name={APP_NAME}\r\n"
        f"Version={BRIDGE_VERSION}\r\n"
        "Author=origin-mcp\r\n"
        "\r\n[Bridge]\r\n"
        f"Port={port}\r\n"
    )
    return content.encode("utf-16")


def _render_autostart_script(*, port: int, payload: str | None = None) -> str:
    # The sole startup entry point; it runs silently on the Origin UI thread.
    payload_path = f" / {payload!r}" if payload else ""
    return f'''# Origin user-profile startup hook; executed on Origin's UI thread.
from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import traceback
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parent{payload_path}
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


def remove_gallery_registration(
    apps_dir: Path,
    *,
    include_legacy: bool = False,
    cleanup: Callable[[str, str], None] | None = None,
) -> Path | None:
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
        if cleanup is not None:
            # Keep the registry as ownership evidence until cleanup finishes.
            for index in sorted(managed):
                package = packages[index]
                cleanup(package.attrib["Label"], package.findtext("FileNameList") or "")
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
                    hint="Retry the same command once Origin releases the locked files.",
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
                    hint="Resolve the file or directory error, then rerun the same command.",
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


_REFRESH_PREFIX = ".origin-mcp-refresh-"
_REFRESH_MARKER = "origin-mcp-owner"
_PAYLOAD_PREFIX = ".origin-mcp-payload-"
_PAYLOAD_MARKER = "origin-mcp-payload"


def _directory_exists(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise OriginMCPError(ErrorCode.PATH_STAGING_ERROR, f"Unexpected directory: {path}")
    return True


def _app_manifest(app_dir: Path, *, recover_first_write: bool = False) -> configparser.ConfigParser:
    raw = plain_bytes(app_dir / BRIDGE_MANIFEST)
    if (
        recover_first_write
        and raw is not None
        and tuple(p.name for p in app_dir.iterdir()) == (BRIDGE_MANIFEST,)
    ):
        initial = _render_bridge_manifest(DEFAULT_BRIDGE_PORT)
        if len(raw) < len(initial) and initial.startswith(raw):
            # A matching profile binding corroborates the incomplete managed marker.
            return configparser.ConfigParser(interpolation=None)
    if raw is None:
        raw = plain_bytes(app_dir / "package.ini")
    config = configparser.ConfigParser(interpolation=None)
    if raw is not None:
        encoding = (
            "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
        )
        config.read_string(raw.decode(encoding))
    if (
        config.get("Package", "ID", fallback="") != str(APP_PKG_ID)
        or config.get("Package", "Name", fallback="") != APP_NAME
        or config.get("Package", "Author", fallback="") != "origin-mcp"
    ):
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            f"Cannot verify ownership of Origin Bridge directory {app_dir}",
        )
    return config


def _installed_port(app_dir: Path, config: configparser.ConfigParser) -> int:
    # The released v0.6.0 launcher carried this value before bridge.ini did.
    script = plain_bytes(app_dir / "autostart_bridge.py") or b""
    match = re.search(rb"""ORIGIN_MCP_BRIDGE_PORT["'],\s*["'](\d+)["']""", script)
    if match:
        return validate_bridge_port(match[1].decode("ascii"))
    if config.has_option("Bridge", "Port"):
        return validate_bridge_port(config.get("Bridge", "Port"))
    return DEFAULT_BRIDGE_PORT


def _refresh_marker(directory: Path) -> bytes:
    return f"origin-mcp App refresh v1 {directory.name}\n".encode("ascii")


def recover_app_refreshes(app_dir: Path) -> None:
    """Restore an interrupted swap and retire only marked transaction paths."""
    for work in app_dir.parent.glob(f"{_REFRESH_PREFIX}*"):
        if work.is_symlink() or not work.is_dir():
            continue
        if plain_bytes(work / _REFRESH_MARKER) != _refresh_marker(work):
            continue
        _directory_exists(work)
        managed = {"stage", "backup", "binding", "payload"}
        if set(p.name for p in work.iterdir()) - {_REFRESH_MARKER, *managed}:
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR, f"Unexpected refresh entries in {work}"
            )
        backup = work / "backup"
        stage = work / "stage"
        if _directory_exists(backup):
            if not _directory_exists(app_dir):
                replace_file_with_retry(backup, app_dir)
            else:
                _app_manifest(app_dir)
                if _directory_exists(stage):
                    raise OriginMCPError(
                        ErrorCode.PATH_STAGING_ERROR,
                        f"App directory changed during publication. Backup preserved in {work}.",
                    )
        for name in sorted(managed):
            _remove_existing_path_with_retry(work / name)
        (work / _REFRESH_MARKER).unlink()
        work.rmdir()


def _payload_owned(payload: Path) -> bool:
    return (
        re.fullmatch(r"\.origin-mcp-payload-[0-9a-f]{64}-[a-z0-9_]+", payload.name) is not None
        and _directory_exists(payload)
        and plain_bytes(payload / _PAYLOAD_MARKER) == payload.name.encode("ascii")
    )


def _write_synced(path: Path, data: bytes) -> None:
    with path.open("wb") as handle:
        if handle.write(data) != len(data):
            raise OSError(f"Short write while staging Bridge file {path}")
        handle.flush()
        os.fsync(handle.fileno())
    if plain_bytes(path) != data:
        raise OSError(f"Could not verify staged Bridge file {path}")


def _stage_runtime(stage: Path) -> tuple[str, dict[str, bytes]]:
    source = Path(__file__).resolve().parent
    package = stage / "origin_mcp_bridge"
    package.mkdir(parents=True)
    modules: dict[str, bytes] = {}
    digest = hashlib.sha256()
    for name in _BRIDGE_MODULES:
        script = _rewrite_bridge_imports((source / name).read_text(encoding="utf-8"))
        data = script.encode("utf-8")
        _write_synced(package / name, data)
        modules[name] = data
        digest.update(hashlib.sha256(data).digest())
    return digest.hexdigest(), modules


def _select_payload(
    app: Path, work: Path, digest: str, modules: dict[str, bytes]
) -> tuple[Path, Path | None]:
    def matches(directory: Path) -> bool:
        package = directory / "origin_mcp_bridge"
        return _directory_exists(package) and all(
            plain_bytes(package / name) == data for name, data in modules.items()
        )

    if matches(app):
        return app, None
    for payload in sorted(app.glob(f"{_PAYLOAD_PREFIX}{digest}-*")):
        if _payload_owned(payload) and matches(payload):
            return payload, None

    nonce = work.name.removeprefix(_REFRESH_PREFIX)
    payload = app / f"{_PAYLOAD_PREFIX}{digest}-{nonce}"
    if _directory_exists(payload):
        raise OSError(f"Unexpected Bridge payload at {payload}")
    pending = work / "payload"
    pending.mkdir()
    _write_synced(pending / _PAYLOAD_MARKER, payload.name.encode("ascii"))
    os.rename(work / "stage" / "origin_mcp_bridge", pending / "origin_mcp_bridge")
    return payload, pending


def _clean_registered_artifacts(apps: Path, label: str, inventory: str) -> list[Path]:
    """Retire only inventoried legacy artifacts while the registry still proves ownership."""
    entries = base64.b64decode("".join(inventory.split()), validate=True).decode("utf-8")
    listed = {item.replace("\\", "/").casefold() for item in entries.split("\0") if item}
    removed: list[Path] = []
    archive = apps / f"{label}.opx"
    if archive.name.casefold() in listed and plain_bytes(archive) is not None:
        archive.unlink()
        removed.append(archive)
    if label != APP_NAME:
        directory = apps / label
        if _directory_exists(directory):
            for name in (
                "package.ini",
                "AppIcon.png",
                "Launch.ogs",
                "start_bridge.py",
                "stop_bridge.py",
            ):
                path = directory / name
                if f"{label}/{name}".casefold() in listed and plain_bytes(path) is not None:
                    path.unlink()
                    removed.append(path)
            package_dir = directory / "origin_mcp_bridge"
            if _directory_exists(package_dir):
                for name in _BRIDGE_MODULES:
                    path = package_dir / name
                    if (
                        f"{label}/origin_mcp_bridge/{name}".casefold() in listed
                        and plain_bytes(path) is not None
                    ):
                        path.unlink()
                        removed.append(path)
                if not any(package_dir.iterdir()):
                    package_dir.rmdir()
                    removed.append(package_dir)
            if not any(directory.iterdir()):
                directory.rmdir()
                removed.append(directory)
    return removed


def _known_launcher(app: Path, port: int) -> None:
    path = app / "autostart_bridge.py"
    raw = plain_bytes(path)
    if raw is None:
        return
    link = re.search(
        rb"^_APP_DIR = Path\(__file__\).resolve\(\).parent / '([.a-z0-9_-]+)'$", raw, re.M
    )
    payload = link[1].decode("ascii") if link else None
    if raw != _render_autostart_script(port=port, payload=payload).encode():
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR, f"Cannot verify ownership of Bridge launcher {path}"
        )


def install_bridge_apps(
    apps_dir: Path,
    *,
    replace: bool = False,
    port: int | None = DEFAULT_BRIDGE_PORT,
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
    try:
        if port is not None:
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
        assert origin_user_files is not None
        prepare_autostart(origin_user_files, enabled=True)
        confirmed_apps_dir = verify_origin_apps_dir(apps_dir)
        if (os.environ.get(ENV_APPS_DIR) or "").strip():
            verify_origin_apps_dir(default_apps_dir(), expected=confirmed_apps_dir)
        # Write to the same confirmed directory used by Origin, even if an
        # existing override was a filesystem alias of that directory.
        apps_dir = confirmed_apps_dir
        app_dir = apps_dir / APP_NAME
    apps_dir.mkdir(parents=True, exist_ok=True)
    with installation_lock(apps_dir):
        recover_app_refreshes(app_dir)
        exists = _directory_exists(app_dir)
        startup_plan = (
            prepare_autostart(origin_user_files, enabled=True)
            if auto_start is True and origin_user_files is not None
            else None
        )
        already_registered = (
            startup_plan is not None
            and startup_plan.original_event is not None
            and startup_plan.original_ini == startup_plan.updated_ini
        )
        installation = Installation(
            apps_dir,
            origin_user_files,
            recover_first_write=startup_plan is not None,
            require_complete_path=exists and not already_registered,
        )
        if installation.state is not None and installation.state.stopped:
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                "An uninstall is incomplete; retry uninstall-bridge before installing.",
            )
        if exists and not replace:
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                f"Origin bridge App files already exist in {app_dir}",
                hint="Use origin-mcp setup to refresh the installed Bridge.",
            )
        try:
            manifest = (
                _app_manifest(
                    app_dir,
                    recover_first_write=startup_plan is not None and installation.state is not None,
                )
                if exists
                else None
            )
            if (
                exists
                and installation.original is not None
                and installation.state is None
                and plain_bytes(app_dir / BRIDGE_MANIFEST) is None
            ):
                raise OriginMCPError(
                    ErrorCode.PATH_STAGING_ERROR,
                    "Cannot associate a truncated binding with this legacy Gallery App.",
                )
            existing_port = _installed_port(app_dir, manifest) if manifest else DEFAULT_BRIDGE_PORT
            if exists:
                _known_launcher(app_dir, existing_port)
            if port is None:
                port = existing_port
            work = Path(tempfile.mkdtemp(prefix=_REFRESH_PREFIX, dir=apps_dir))
            (work / _REFRESH_MARKER).write_bytes(_refresh_marker(work))
            stage = work / "stage"
            digest, modules = _stage_runtime(stage)
            payload, pending = (
                _select_payload(app_dir, work, digest, modules) if exists else (app_dir, None)
            )
            manifest_file = stage / BRIDGE_MANIFEST
            launcher = stage / "autostart_bridge.py"
            for path, data in (
                (manifest_file, _render_bridge_manifest(port)),
                (
                    launcher,
                    _render_autostart_script(
                        port=port, payload=payload.name if payload != app_dir else None
                    ).encode(),
                ),
            ):
                _write_synced(path, data)
            if auto_start is True and origin_user_files is not None:
                installation.reserve(origin_user_files, stage=work / "binding")

            removed: list[Path] = []

            def clean(label: str, inventory: str) -> None:
                removed.extend(_clean_registered_artifacts(apps_dir, label, inventory))

            opx_list_path = remove_gallery_registration(
                apps_dir, include_legacy=replace, cleanup=clean if replace else None
            )
            if exists:
                # The directory and old launcher remain usable until the new
                # launcher switches atomically to a complete immutable package.
                if pending is not None:
                    replace_file_with_retry(pending, payload)
                replace_file_with_retry(launcher, app_dir / launcher.name)
                replace_file_with_retry(manifest_file, app_dir / manifest_file.name)
            else:
                replace_file_with_retry(stage, app_dir)
            created = [
                app_dir / launcher.name,
                app_dir / manifest_file.name,
                *(payload / "origin_mcp_bridge" / name for name in modules),
            ]
            recover_app_refreshes(app_dir)
        except (OSError, UnicodeError, ValueError, configparser.Error) as exc:
            with contextlib.suppress(OSError, OriginMCPError, UnicodeError, configparser.Error):
                recover_app_refreshes(app_dir)
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                f"Could not stage or publish the Origin Bridge in {app_dir}: {exc}",
                details={"path": str(app_dir)},
                hint="Resolve the file or directory error, then rerun the same command.",
            ) from exc
        except OriginMCPError:
            with contextlib.suppress(OSError, OriginMCPError, UnicodeError, configparser.Error):
                recover_app_refreshes(app_dir)
            raise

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
