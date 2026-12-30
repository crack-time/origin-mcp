"""Scoped, retryable removal of the v0.4 Origin Bridge (not the MCP client/tool)."""

from __future__ import annotations

import codecs
import configparser
import os
import stat
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from origin_mcp.bridge.autostart import _atomic_write
from origin_mcp.bridge.installation import Installation, StopReceipt, plain_bytes, portable_path
from origin_mcp.bridge.installer import (
    _BRIDGE_MODULES,
    APP_NAME,
    APP_PKG_ID,
    START_APP_NAME,
    STOP_APP_NAME,
    revoke_bridge_autostart,
)
from origin_mcp.bridge_client import DiscoveredInstance, OriginBridgeClient
from origin_mcp.paths import ENV_APPS_DIR, default_apps_dir, to_local_path, verify_origin_apps_dir
from origin_mcp.protocol import ErrorCode, HandshakeInfo, OriginMCPError

_STEPS = (
    "scope",
    "startup_registration",
    "running_bridges",
    "startup_handler",
    "app_registration",
    "bridge_files",
)
_RETRY_HINT = (
    "Keep Origin windows and projects intact. Resolve the file lock or ownership ambiguity, "
    "then retry uninstall-bridge with the same verified paths before removing the MCP entry or CLI."
)


def _failure(message: str, **details: Any) -> OriginMCPError:
    return OriginMCPError(ErrorCode.PATH_STAGING_ERROR, message, details=details, hint=_RETRY_HINT)


def _entry(path: Path) -> os.stat_result | None:
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _require_plain(path: Path, *, directory: bool) -> bool:
    info = _entry(path)
    if info is None:
        return False
    if (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or stat.S_ISLNK(info.st_mode)
        or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
    ):
        raise _failure(
            "Refusing to remove or follow an unexpected filesystem entry", path=str(path)
        )
    return True


def _same_directory(left: Path, right: Path) -> bool:
    # A missing target directory cannot be a live instance's existing Apps
    # directory. Any other identity error is ambiguous and must stop uninstall.
    if _entry(right) is None:
        return False
    return left.samefile(right)


def _read_runtime_dir(client: OriginBridgeClient, expr: str) -> Path:
    value = client.eval_labtalk(expr, timeout=3.0)
    if not isinstance(value, str) or not value.strip():
        raise _failure(f"Origin did not report {expr}; cannot verify uninstall scope")
    path = to_local_path(value)
    if not path.is_absolute() or not path.is_dir():
        raise _failure(f"Cannot verify Origin {expr} directory", path=str(path))
    return path


def _scoped_instances(
    client: OriginBridgeClient, origin_user_files: Path, apps_dir: Path
) -> list[DiscoveredInstance]:
    # Discovery normally tolerates missing/inaccessible directories. A removal
    # must distinguish an empty registry from a directory we could not inspect.
    if _entry(client.instances_dir) is not None:
        list(client.instances_dir.iterdir())
    _entry(client.legacy_handshake_path)
    # Never prune or stop other instances as a side effect of discovery.
    discovery = client.discover_instances(include_status=False, prune_stale=False)
    if discovery.unreachable_files:
        raise _failure(
            "Unreachable Bridge registry entries prevent verifying uninstall scope",
            paths=[str(p) for p in discovery.unreachable_files],
        )
    selected = []
    for instance in discovery.instances:
        pinned = client.pin_instance(instance)
        actual_apps = _read_runtime_dir(pinned, "%@A")
        if not _same_directory(actual_apps, apps_dir):
            continue
        actual_uff = _read_runtime_dir(pinned, "%Y")
        if not _same_directory(actual_uff, origin_user_files):
            raise _failure(
                "Another Origin profile is using the shared Apps directory; "
                "refusing to remove its App",
                pid=instance.pid,
                origin_user_files=str(actual_uff),
            )
        selected.append(instance)
    return selected


def _finish_stopped_handshakes(
    installation: Installation, client: OriginBridgeClient, report: dict[str, Any]
) -> None:
    """Retry only verified stop receipts, never prune arbitrary unreachable files."""
    if installation.state is None or not installation.state.stopped:
        return
    discovery = client.discover_instances(include_status=False, prune_stale=False)
    for receipt in list(installation.state.stopped):
        # Restrict the recorded path to this invocation's actual registry.
        expected = client.instances_dir / f"bridge-{receipt.pid}.json"
        path = to_local_path(receipt.path)
        allowed = (expected, client.legacy_handshake_path)
        if not any(
            portable_path(candidate) == receipt.path
            or (
                path.name == candidate.name
                and path.parent.is_dir()
                and candidate.parent.is_dir()
                and path.parent.samefile(candidate.parent)
            )
            for candidate in allowed
        ):
            raise _failure(
                "Stopped Bridge receipt belongs to a different registry; retained",
                path=str(path),
            )
        raw = plain_bytes(path)
        if raw is not None:
            if not receipt.matches(raw) or any(
                instance.pid == receipt.pid for instance in discovery.instances
            ):
                raise _failure(
                    "Stopped Bridge handshake was replaced or is live; retained",
                    pid=receipt.pid,
                    path=str(path),
                )
            # Check the exact authenticated snapshot again immediately before
            # removing it. A locked or changed file remains for a safe retry.
            if plain_bytes(path) != raw:
                raise _failure("Stopped Bridge handshake changed; retained", path=str(path))
            path.unlink(missing_ok=True)
            report["removed_paths"].append(str(path))
        report["stopped_pids"].append(receipt.pid)
        installation.state.stopped.remove(receipt)
        installation.save()


def _stop_scoped_instance(
    installation: Installation,
    client: OriginBridgeClient,
    instance: DiscoveredInstance,
    report: dict[str, Any],
) -> None:
    path = instance.handshake_path
    raw = plain_bytes(path)
    if raw is None:
        raise _failure("Target handshake disappeared before stop; retry scope verification")
    try:
        snapshot = HandshakeInfo.model_validate_json(raw)
    except ValidationError as exc:
        raise _failure("Cannot verify target handshake before stop", path=str(path)) from exc
    if snapshot != instance.handshake:
        raise _failure("Target handshake changed before stop; retained", path=str(path))
    receipt = StopReceipt.from_snapshot(path, instance.pid, raw)
    result = client.pin_instance(instance).stop_bridge()
    if result.get("stopped") is not True:
        raise _failure("Could not confirm Bridge stop", pid=instance.pid)
    report["stopped_pids"].append(instance.pid)
    # Persist confirmation before inspecting the file. A Windows sharing lock
    # may prevent removal even after the server acknowledges and shuts down.
    assert installation.state is not None
    installation.state.stopped.append(receipt)
    installation.save()
    if _entry(path) is not None:
        raise _failure(
            "Bridge stop acknowledged, but owned handshake remains; unlock and retry",
            pid=instance.pid,
            path=str(path),
        )
    installation.state.stopped.remove(receipt)
    installation.save()


def _remove_app_registration(apps_dir: Path) -> None:
    opx = apps_dir / "OPXList.xml"
    if not _require_plain(opx, directory=False):
        return
    original = opx.read_bytes()
    try:
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
        root = ET.fromstring(original, parser=parser)
    except ET.ParseError as exc:
        raise _failure(f"Cannot read OPXList.xml: {exc}", path=str(opx)) from exc
    if root.tag != "OriginStorage":
        raise _failure("Unrecognized OPXList.xml root", path=str(opx))
    managed = []
    for package in root.findall("Package"):
        if package.get("Label") in (START_APP_NAME, STOP_APP_NAME):
            raise _failure(
                "Legacy Bridge registration remains; verify ownership before removal", path=str(opx)
            )
        if package.get("Label") != APP_NAME:
            continue
        if (
            package.get("PkgID") != str(APP_PKG_ID)
            or package.findtext("Package/Author") != "origin-mcp"
        ):
            raise _failure("Cannot verify ownership of Gallery registration", path=str(opx))
        managed.append(package)
    if not managed:
        return
    for package in managed:
        root.remove(package)
    ET.register_namespace("dt", "urn:schemas-microsoft-com:datatypes")
    encoding = (
        "utf-16" if original.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8"
    )
    updated = ET.tostring(root, encoding=encoding, xml_declaration=True)
    if opx.read_bytes() != original:
        raise _failure("OPXList.xml changed; refusing to overwrite", path=str(opx))
    # Same protection as Origin.ini: no stale snapshot replay on sharing conflicts.
    _atomic_write(opx, updated, retry=False)


def _remove_bridge_files(apps_dir: Path, removed: list[str]) -> None:
    """Remove only known v0.4 managed paths. Keep manifest until final removal for retries."""
    app = apps_dir / APP_NAME
    for name in (
        f"{APP_NAME}.opx",
        START_APP_NAME,
        STOP_APP_NAME,
        f"{START_APP_NAME}.opx",
        f"{STOP_APP_NAME}.opx",
    ):
        if _entry(apps_dir / name) is not None:
            raise _failure(
                "Legacy Bridge artifact remains; verify ownership before removal",
                path=str(apps_dir / name),
            )
    if not _require_plain(app, directory=True):
        return
    manifest = app / "package.ini"
    if not _require_plain(manifest, directory=False):
        if not any(app.iterdir()):
            app.rmdir()
            removed.append(str(app))
            return
        raise _failure("Bridge manifest missing; cannot verify ownership", path=str(app))
    raw = manifest.read_bytes()
    encoding = (
        "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    )
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(raw.decode(encoding))
    if (
        cfg.get("Package", "ID", fallback="") != str(APP_PKG_ID)
        or cfg.get("Package", "Name", fallback="") != APP_NAME
        or cfg.get("Package", "Author", fallback="") != "origin-mcp"
    ):
        raise _failure("Cannot verify Bridge App manifest ownership", path=str(manifest))

    files: list[Path] = []
    dirs: list[Path] = []
    top_scripts = {"toggle_bridge.py", "autostart_bridge.py"}

    def scan(directory: Path, names: set[str], scripts: set[str], *, top: bool = False) -> None:
        for child in directory.iterdir():
            if child.name in names:
                _require_plain(child, directory=False)
                if child != manifest:
                    files.append(child)
            elif top and child.name == "origin_mcp_bridge":
                _require_plain(child, directory=True)
                scan(child, set(_BRIDGE_MODULES), set(_BRIDGE_MODULES))
                dirs.append(child)
            elif child.name == "__pycache__":
                _require_plain(child, directory=True)
                for cache in child.iterdir():
                    if not any(
                        cache.name.startswith(name[:-3] + ".") and cache.suffix == ".pyc"
                        for name in scripts
                    ):
                        raise _failure("Unrecognized Bridge cache file retained", path=str(cache))
                    _require_plain(cache, directory=False)
                    files.append(cache)
                dirs.append(child)
            else:
                raise _failure("Unrecognized file in Bridge App retained", path=str(child))

    scan(app, {"package.ini", "Launch.ogs", "AppIcon.png", *top_scripts}, top_scripts, top=True)
    for path in files:
        if _require_plain(path, directory=False):
            path.unlink()
            removed.append(str(path))
    for path in dirs:
        path.rmdir()
        removed.append(str(path))
    # Recheck ownership marker before deleting it; retry can use it after any
    # earlier failed deletion. A remaining empty folder is safe to remove.
    if manifest.read_bytes() != raw:
        raise _failure("Bridge manifest changed during uninstall", path=str(manifest))
    manifest.unlink()
    removed.append(str(manifest))
    app.rmdir()
    removed.append(str(app))


def uninstall_bridge_apps(
    apps_dir: Path,
    origin_user_files: Path,
    *,
    client: OriginBridgeClient | None = None,
) -> dict[str, Any]:
    """Remove the scoped Bridge; caller must subsequently remove client entry and CLI."""
    steps = dict.fromkeys(_STEPS, "pending")
    report: dict[str, Any] = {
        "ok": False,
        "steps": steps,
        "origin_user_files": str(origin_user_files),
        "apps_dir": str(apps_dir),
        "stopped_pids": [],
        "removed_paths": [],
        "client_config": "pending",
        "mcp_package": "pending",
    }
    step = "scope"
    try:
        apps_dir = verify_origin_apps_dir(apps_dir)
        if (os.environ.get(ENV_APPS_DIR) or "").strip():
            verify_origin_apps_dir(default_apps_dir(), expected=apps_dir)
        report["apps_dir"] = str(apps_dir)
        _require_plain(apps_dir, directory=True)
        origin_user_files = origin_user_files.resolve(strict=True)
        report["origin_user_files"] = str(origin_user_files)
        if not _require_plain(origin_user_files / "Origin.ini", directory=False):
            raise _failure("Origin.ini not found", path=str(origin_user_files / "Origin.ini"))
        client = client if client is not None else OriginBridgeClient()
        if client.is_pinned_single_file:
            raise _failure(
                "Uninstall requires per-PID discovery; remove legacy fixed handshake settings first"
            )
        installation = Installation(apps_dir, origin_user_files)
        # A prior authenticated stop may leave its exact registry file locked.
        # Finish those receipts before requiring ordinary live scope checks.
        if installation.state is not None and installation.state.stopped:
            step = "running_bridges"
            _finish_stopped_handshakes(installation, client, report)
            step = "scope"
        # Fail closed before changing a shared installation used by another profile.
        _scoped_instances(client, origin_user_files, apps_dir)
        if installation.state is None and apps_dir.is_dir():
            installation.reserve(origin_user_files)
        steps[step] = "complete"
        step = "startup_registration"
        event, retained = revoke_bridge_autostart(origin_user_files)
        report["startup_event_path"] = str(event)
        report["startup_event_retained"] = retained
        steps[step] = "complete"
        steps["startup_handler"] = "failed" if retained else "complete"
        step = "running_bridges"
        for instance in _scoped_instances(client, origin_user_files, apps_dir):
            _stop_scoped_instance(installation, client, instance, report)
        if _scoped_instances(client, origin_user_files, apps_dir):
            raise _failure("A target Bridge restarted during uninstall; retry after it stops")
        steps[step] = "complete"
        step = "startup_handler"
        if retained:
            raise _failure(
                "Startup registration removed, but handler retained (locked or unverified)",
                path=str(event),
            )
        steps[step] = "complete"
        step = "app_registration"
        _remove_app_registration(apps_dir)
        steps[step] = "complete"
        step = "bridge_files"
        _remove_bridge_files(apps_dir, report["removed_paths"])
        had_binding = installation.original is not None
        installation.remove()
        if had_binding:
            report["removed_paths"].append(str(installation.path))
        steps[step] = "complete"
        report["ok"] = True
    except (OriginMCPError, OSError, UnicodeError, configparser.Error) as exc:
        steps[step] = "failed"
        report["failed_step"] = step
        error = exc if isinstance(exc, OriginMCPError) else _failure(str(exc))
        report["error"] = error.to_dict()
        report["retry_hint"] = _RETRY_HINT
    return report
