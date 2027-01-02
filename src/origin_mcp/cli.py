"""CLI entry points: stdio MCP server, install-bridge, doctor, and status."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from origin_mcp import __version__
from origin_mcp.bridge.installer import install_bridge_apps
from origin_mcp.bridge.uninstall import uninstall_bridge_apps
from origin_mcp.bridge.wire import BRIDGE_VERSION, DEFAULT_BRIDGE_PORT
from origin_mcp.bridge_client import OriginBridgeClient
from origin_mcp.paths import (
    ENV_APPS_DIR,
    default_apps_dir,
    default_handshake_path,
    default_instances_dir,
    default_preview_dir,
    default_windows_temp_dir,
    detect_runtime_mode,
    detect_windows_user,
    explicit_handshake_path,
    is_windows,
    is_windows_path,
    is_wsl,
    origin_profile_apps_dir,
    to_local_path,
)
from origin_mcp.protocol import PROTOCOL_VERSION, ErrorCode, OriginMCPError
from origin_mcp.server import create_server
from origin_mcp.tools.implementations import origin_status


def _configure_stdio_utf8() -> None:
    """Ensure UTF-8 text streams on native Windows (avoids GBK/CP1252 console encoding issues)."""
    if not is_windows():
        return
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(OSError, ValueError):
                reconfigure(encoding="utf-8", errors="replace")


def _resolve_cli_path(raw: str) -> Path:
    """Resolve a CLI path argument into a local ``Path`` for both Win-to-Win and WSL-to-Win."""
    if is_windows() or is_windows_path(raw):
        return to_local_path(raw)
    return Path(raw)


_PINNED_HANDSHAKE_WARNING = (
    "Legacy fixed handshake mode detected. Automatic Bridge requires per-PID discovery. "
    "Remove --handshake and ORIGIN_MCP_BRIDGE_HANDSHAKE from the MCP server's "
    "args/env, preserve its other settings, and restart the MCP client."
)


def _cmd_serve(args: argparse.Namespace) -> int:
    _configure_stdio_utf8()
    hs = _resolve_cli_path(args.handshake) if args.handshake else None
    if hs is not None or explicit_handshake_path() is not None:
        print(_PINNED_HANDSHAKE_WARNING, file=sys.stderr)
    server = create_server(handshake_path=hs)
    server.run(transport="stdio")
    return 0


def _cmd_install_bridge(args: argparse.Namespace) -> int:
    try:
        user_files = _resolve_cli_path(args.origin_user_files) if args.origin_user_files else None
        if args.apps_dir:
            apps_dir = _resolve_cli_path(args.apps_dir)
        elif args.auto_start is True and not (os.environ.get(ENV_APPS_DIR) or "").strip():
            apps_dir = origin_profile_apps_dir()
        else:
            apps_dir = default_apps_dir()
        result = install_bridge_apps(
            apps_dir,
            replace=bool(args.replace),
            port=args.port,
            handshake_path=args.handshake,
            auto_start=args.auto_start,
            origin_user_files=user_files,
        )
    except OriginMCPError as exc:
        print(json.dumps({"ok": False, "error": exc.to_dict()}, indent=2), file=sys.stderr)
        return 1
    except OSError as exc:
        error = OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            f"Could not install the Origin Bridge: {exc}",
            hint="Resolve the file or directory error, then rerun the same command.",
        )
        print(json.dumps({"ok": False, "error": error.to_dict()}, indent=2), file=sys.stderr)
        return 1

    payload = {
        "ok": True,
        "mcp_version": __version__,
        "bridge_version": BRIDGE_VERSION,
        "protocol_version": PROTOCOL_VERSION,
        "runtime_mode": detect_runtime_mode(),
        "apps_dir": str(result.apps_dir) if result.app_refreshed else None,
        "app_dir": str(result.app_dir) if result.app_refreshed else None,
        "opx_list_path": (
            str(result.opx_list_path)
            if result.app_refreshed and result.opx_list_path is not None
            else None
        ),
        "app_refreshed": result.app_refreshed,
        "startup_event_retained": result.startup_event_retained,
        "removed_paths": [str(p) for p in result.removed_paths],
        "created_files_count": len(result.created_files),
        "auto_start": result.auto_start,
        "activation": "next_origin_launch" if result.auto_start is not None else None,
        "origin_user_files": str(user_files) if result.auto_start is not None else None,
        "startup_event_path": (
            str(result.startup_event_path) if result.startup_event_path is not None else None
        ),
    }
    if result.auto_start:
        payload["next_step"] = (
            "Open Origin normally with the registered User Files Folder to load this Bridge. "
            "Run origin-mcp doctor in the MCP client's launch environment."
        )
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_uninstall_bridge(args: argparse.Namespace) -> int:
    try:
        if args.handshake or explicit_handshake_path() is not None:
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                "Uninstall requires per-PID discovery; remove legacy fixed handshake "
                "settings first.",
            )
        apps_dir = (
            _resolve_cli_path(args.apps_dir)
            if args.apps_dir
            else default_apps_dir()
            if (os.environ.get(ENV_APPS_DIR) or "").strip()
            else origin_profile_apps_dir()
        )
        report = uninstall_bridge_apps(apps_dir, _resolve_cli_path(args.origin_user_files))
    except OriginMCPError as exc:
        report = {"ok": False, "failed_step": "scope", "error": exc.to_dict()}
    print(json.dumps(report, indent=2), file=sys.stdout if report["ok"] else sys.stderr)
    return 0 if report["ok"] else 1


def _cmd_status(args: argparse.Namespace) -> int:
    hs = _resolve_cli_path(args.handshake) if args.handshake else None
    client = OriginBridgeClient(handshake_path=hs)
    try:
        st = origin_status(
            client,
            target=args.target,
            timeout_s=float(args.timeout),
        )
    except OriginMCPError as exc:
        print(json.dumps({"ok": False, "error": exc.to_dict()}, indent=2))
        return 1

    print(json.dumps({"ok": True, "data": st.model_dump(mode="json")}, indent=2))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    explicit_hs = _resolve_cli_path(args.handshake) if args.handshake else explicit_handshake_path()
    hs_path = explicit_hs if explicit_hs is not None else default_handshake_path()
    instances_dir = default_instances_dir()
    temp_dir = default_windows_temp_dir()
    preview_dir = default_preview_dir()
    apps_dir = default_apps_dir()
    runtime_mode = detect_runtime_mode()
    temp_ascii_safe = str(temp_dir).isascii()

    warnings: list[str] = []
    if explicit_hs is not None:
        warnings.append(_PINNED_HANDSHAKE_WARNING)
    report: dict[str, Any] = {
        "version": __version__,
        "expected_bridge_version": BRIDGE_VERSION,
        "mcp_protocol_version": PROTOCOL_VERSION,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "runtime_mode": runtime_mode,
        "is_windows": is_windows(),
        "is_wsl": is_wsl(),
        "windows_user": detect_windows_user(),
        "windows_temp_dir": str(temp_dir),
        "windows_temp_exists": temp_dir.is_dir(),
        "windows_temp_ascii_safe": temp_ascii_safe,
        "preview_dir": str(preview_dir),
        "apps_dir": str(apps_dir),
        "apps_dir_exists": apps_dir.is_dir(),
        "instances_dir": str(instances_dir),
        "instances_dir_exists": instances_dir.is_dir(),
        "handshake_path": str(hs_path),
        "handshake_exists": hs_path.is_file(),
        "pinned_handshake_mode": explicit_hs is not None,
        "pruned_stale_files": [],
        "pruned_stale_details": [],
        "pruned_stale_count": 0,
        "unreachable_files": [],
        "unreachable_details": [],
        "instance_count": 0,
        "instances": [],
        "bridge_heartbeat": None,
        "selected_instance": None,
        "incompatible_candidates": [],
        "warnings": warnings,
        "healthy": False,
    }
    if not temp_ascii_safe:
        report["windows_temp_hint"] = (
            "Windows Temp path contains non-ASCII characters; set "
            r"ORIGIN_MCP_TEMP_DIR=C:\OriginMCPTemp so Origin always receives pure-ASCII paths."
        )

    client = OriginBridgeClient(handshake_path=explicit_hs)
    disc = client.discover_instances(include_status=True, prune_stale=True, status_timeout_s=4.0)
    report["pruned_stale_files"] = [str(p) for p in disc.pruned_files]
    report["pruned_stale_details"] = [f.to_dict() for f in disc.pruned_details]
    report["pruned_stale_count"] = len(disc.pruned_files)
    report["unreachable_files"] = [str(p) for p in disc.unreachable_files]
    report["unreachable_details"] = [f.to_dict() for f in disc.unreachable_details]
    report["instance_count"] = len(disc.candidates)
    report["instances"] = [inst.to_brief_dict() for inst in disc.candidates]
    report["incompatible_candidates"] = [inst.to_brief_dict() for inst in disc.incompatible]

    try:
        selected = client.resolve_target(disc, args.target)
        report["bridge_heartbeat"] = selected.heartbeat.model_dump(mode="json")
        info = selected.to_brief_dict(is_selected=True)
        if not selected.project_verified:
            info.update(project_name=None, project_path=None)
        report["selected_instance"] = info
        selected.require_compatible()
        selected.require_status()
        if selected.bridge_version != BRIDGE_VERSION:
            warnings.append(
                f"The running Bridge is v{selected.bridge_version}. "
                f"This MCP installation bundles v{BRIDGE_VERSION}."
            )
        project = selected.project_path or "an untitled project"
        report["summary"] = (
            f"Origin {selected.origin_version} {selected.instance_id} has {project} open. "
            f"MCP v{__version__} and Bridge v{selected.bridge_version} use "
            f"protocol {selected.handshake.protocol_version}."
        )
        report["healthy"] = True
    except OriginMCPError as exc:
        report["error"] = exc.to_dict()
        report["summary"] = exc.message
        if exc.code == ErrorCode.AMBIGUOUS_ORIGIN_TARGET:
            report["selection_hint"] = (
                "Run origin-mcp doctor --target pid:<PID>. Pass the same target to tools, "
                "or call origin_status(target='pid:<PID>', select=True) in the MCP session."
            )

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["healthy"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="origin-mcp",
        description="Clean-room Origin / OriginPro (2026/2027) MCP server and Windows bridge CLI.",
    )
    parser.add_argument("--version", action="version", version=f"origin-mcp {__version__}")
    parser.add_argument(
        "--handshake",
        default=None,
        help="Legacy fixed handshake; unsupported with automatic Bridge.",
    )

    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="Run the FastMCP stdio server (default action).")
    p_serve.add_argument(
        "--handshake",
        default=argparse.SUPPRESS,
        help="Legacy fixed handshake; unsupported with automatic Bridge.",
    )
    p_serve.set_defaults(func=_cmd_serve)

    p_setup = sub.add_parser(
        "setup", help="Install or refresh the bundled Bridge for the verified Origin profile."
    )
    p_setup.add_argument(
        "--origin-user-files", required=True, help="Verified Origin User Files Folder (%%Y)."
    )
    p_setup.set_defaults(
        func=_cmd_install_bridge,
        auto_start=True,
        replace=True,
        apps_dir=None,
        port=None,
    )

    p_install = sub.add_parser(
        "install-bridge",
        help="Install the automatic Origin Bridge runtime (no Gallery entry).",
    )
    p_install.add_argument(
        "--apps-dir",
        default=None,
        help="Target OriginLab Apps directory (defaults to auto-detected Windows Apps dir).",
    )
    p_install.add_argument(
        "--replace",
        action="store_true",
        help="Refresh the existing Bridge and remove verified legacy App artifacts.",
    )
    p_install.add_argument(
        "--port",
        type=int,
        default=DEFAULT_BRIDGE_PORT,
        help=f"Loopback TCP port for the Origin bridge (default: {DEFAULT_BRIDGE_PORT}).",
    )
    p_install.add_argument(
        "--handshake",
        default=argparse.SUPPRESS,
        help="Legacy fixed handshake is no longer supported by the installer.",
    )
    p_install.add_argument(
        "--auto-start",
        action="store_true",
        help="Opt in for future windows of this profile (requires --origin-user-files).",
    )
    p_install.add_argument(
        "--origin-user-files",
        default=None,
        help=("User Files Folder (%%Y) containing Origin.ini; changes apply on next launch."),
    )
    p_install.set_defaults(func=_cmd_install_bridge, auto_start=None)

    p_uninstall = sub.add_parser(
        "uninstall-bridge",
        help="Remove the verified Origin profile's startup registration and Bridge App.",
    )
    p_uninstall.add_argument(
        "--origin-user-files", required=True, help="Verified Origin User Files Folder (%%Y)."
    )
    p_uninstall.add_argument(
        "--apps-dir", default=None, help="Verified Origin Apps directory (%%@A)."
    )
    p_uninstall.set_defaults(func=_cmd_uninstall_bridge)

    p_status = sub.add_parser("status", help="Inspect live Origin bridge status.")
    p_status.add_argument("--handshake", default=argparse.SUPPRESS)
    p_status.add_argument("--timeout", type=float, default=5.0)
    p_status.set_defaults(func=_cmd_status)

    p_doctor = sub.add_parser("doctor", help="Run environment, path, and live bridge diagnostics.")
    p_doctor.add_argument("--handshake", default=argparse.SUPPRESS)
    p_doctor.set_defaults(func=_cmd_doctor)
    for command in (p_status, p_doctor):
        command.add_argument(
            "--target",
            help="Origin instance selector (project name, full path, pid:<N>, port:<N>).",
        )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command is None:
        return _cmd_serve(args)
    handler = args.func
    return int(handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
