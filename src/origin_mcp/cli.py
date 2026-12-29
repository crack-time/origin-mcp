"""CLI entry points: stdio MCP server, install-bridge, doctor, and status."""

from __future__ import annotations

import argparse
import json
import platform
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from origin_mcp import __version__
from origin_mcp.bridge.installer import install_bridge_apps
from origin_mcp.bridge.wire import DEFAULT_BRIDGE_PORT
from origin_mcp.bridge_client import OriginBridgeClient
from origin_mcp.protocol import OriginMCPError
from origin_mcp.server import create_server
from origin_mcp.tools.implementations import origin_status
from origin_mcp.wsl_path import (
    default_apps_dir,
    default_handshake_path,
    default_windows_temp_dir,
    detect_windows_user,
    is_wsl,
)


def _cmd_serve(args: argparse.Namespace) -> int:
    hs = Path(args.handshake) if args.handshake else None
    server = create_server(handshake_path=hs)
    server.run(transport="stdio")
    return 0


def _cmd_install_bridge(args: argparse.Namespace) -> int:
    apps_dir = Path(args.apps_dir) if args.apps_dir else default_apps_dir()
    try:
        result = install_bridge_apps(
            apps_dir,
            replace=bool(args.replace),
            port=int(args.port),
            handshake_path=args.handshake,
        )
    except OriginMCPError as exc:
        print(json.dumps({"ok": False, "error": exc.to_dict()}, indent=2), file=sys.stderr)
        return 1

    payload = {
        "ok": True,
        "apps_dir": str(result.apps_dir),
        "start_app_dir": str(result.start_app_dir),
        "stop_app_dir": str(result.stop_app_dir),
        "opx_list_path": str(result.opx_list_path),
        "removed_paths": [str(p) for p in result.removed_paths],
        "created_files_count": len(result.created_files),
    }
    print(json.dumps(payload, indent=2))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    hs = Path(args.handshake) if args.handshake else None
    client = OriginBridgeClient(handshake_path=hs)
    try:
        st = origin_status(client, stop_bridge=bool(args.stop), timeout_s=float(args.timeout))
    except OriginMCPError as exc:
        print(json.dumps({"ok": False, "error": exc.to_dict()}, indent=2))
        return 1

    print(json.dumps({"ok": True, "data": st.model_dump(mode="json")}, indent=2))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    hs_path = Path(args.handshake) if args.handshake else default_handshake_path()
    temp_dir = default_windows_temp_dir()
    apps_dir = default_apps_dir()

    report: dict[str, Any] = {
        "version": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "is_wsl": is_wsl(),
        "windows_user": detect_windows_user(),
        "windows_temp_dir": str(temp_dir),
        "windows_temp_exists": temp_dir.is_dir(),
        "apps_dir": str(apps_dir),
        "apps_dir_exists": apps_dir.is_dir(),
        "handshake_path": str(hs_path),
        "handshake_exists": hs_path.is_file(),
        "bridge_heartbeat": None,
        "origin_status": None,
        "healthy": False,
    }

    client = OriginBridgeClient(handshake_path=hs_path)
    try:
        hb = client.heartbeat(timeout=2.0)
        report["bridge_heartbeat"] = hb.model_dump(mode="json")
        st = origin_status(client, timeout_s=4.0)
        report["origin_status"] = st.model_dump(mode="json")
        report["healthy"] = bool(st.connected and st.ui_healthy)
    except OriginMCPError as exc:
        report["error"] = exc.to_dict()

    print(json.dumps(report, indent=2))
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
        help="Explicit path to bridge.json handshake file (overrides ORIGIN_MCP_BRIDGE_HANDSHAKE).",
    )

    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="Run the FastMCP stdio server (default action).")
    p_serve.add_argument("--handshake", default=argparse.SUPPRESS)
    p_serve.set_defaults(func=_cmd_serve)

    p_install = sub.add_parser(
        "install-bridge",
        help="Install Origin MCP Bridge Start & Stop Apps into OriginLab's Apps directory.",
    )
    p_install.add_argument(
        "--apps-dir",
        default=None,
        help="Target OriginLab Apps directory (defaults to auto-detected Windows Apps dir).",
    )
    p_install.add_argument(
        "--replace",
        action="store_true",
        help="Remove any existing Origin MCP Bridge Start/Stop folders and .opx files first.",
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
        help="Optional fixed handshake path (normalized to Windows format in launch scripts).",
    )
    p_install.set_defaults(func=_cmd_install_bridge)

    p_status = sub.add_parser("status", help="Inspect live Origin bridge status or stop it.")
    p_status.add_argument("--handshake", default=argparse.SUPPRESS)
    p_status.add_argument("--stop", action="store_true", help="Stop the running Origin bridge.")
    p_status.add_argument("--timeout", type=float, default=5.0)
    p_status.set_defaults(func=_cmd_status)

    p_doctor = sub.add_parser("doctor", help="Run environment, path, and live bridge diagnostics.")
    p_doctor.add_argument("--handshake", default=argparse.SUPPRESS)
    p_doctor.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command is None:
        return _cmd_serve(args)
    handler = args.func
    return int(handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
