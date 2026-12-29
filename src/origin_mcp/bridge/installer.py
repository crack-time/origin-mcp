"""Clean-room installer for Windows Origin 2027 App folders (Start & Stop)."""

from __future__ import annotations

import shutil
import struct
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from origin_mcp.bridge.wire import BRIDGE_VERSION, DEFAULT_BRIDGE_PORT
from origin_mcp.protocol import ErrorCode, OriginMCPError

START_APP_NAME = "Origin MCP Bridge Start"
STOP_APP_NAME = "Origin MCP Bridge Stop"
_BRIDGE_MODULES = ("__init__.py", "wire.py", "runtime.py", "dispatcher.py", "server.py")


@dataclass(frozen=True)
class InstallResult:
    """Summary of an Origin bridge App installation."""

    apps_dir: Path
    start_app_dir: Path
    stop_app_dir: Path
    removed_paths: list[Path] = field(default_factory=list)
    created_files: list[Path] = field(default_factory=list)


def _make_minimal_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Generate a valid solid-color RGB PNG icon using pure stdlib ``zlib`` + ``struct``."""
    r, g, b = rgb
    row = b"\x00" + bytes([r, g, b]) * width
    raw = row * height

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, level=9))
        + _chunk(b"IEND", b"")
    )


def _render_package_ini(*, pkg_id: int, name: str, description: str) -> bytes:
    """Render an Origin-compatible UTF-16LE (with BOM) ``package.ini`` manifest."""
    content = (
        "[Package]\r\n"
        f"ID={pkg_id}\r\n"
        "Type=1\r\n"
        f"Name={name}\r\n"
        f"Description={description}\r\n"
        f"Version={BRIDGE_VERSION}\r\n"
        "Author=origin-mcp\r\n"
        "Category=Automation\r\n"
        "License=MIT\r\n"
        "\r\n"
        "[Origin]\r\n"
        "Version=10.30\r\n"
        "Pro=0\r\n"
        "\r\n"
        "[App]\r\n"
        "Icon=AppIcon.png\r\n"
        "LaunchScript=Launch.ogs\r\n"
        "\r\n"
        "[AppEnable]\r\n"
        "Always=1\r\n"
        "Graph=1\r\n"
        "Workbook=1\r\n"
        "Matrixbook=1\r\n"
        "Image=1\r\n"
        "Layout=1\r\n"
    )
    return content.encode("utf-16")


def _render_start_ogs() -> str:
    return f'[Main]\r\n    run -pyf "%@A{START_APP_NAME}\\start_bridge.py";\r\n'


def _render_stop_ogs() -> str:
    return f'[Main]\r\n    run -pyf "%@A{STOP_APP_NAME}\\stop_bridge.py";\r\n'


def _render_start_script(*, port: int, handshake_path: str | None) -> str:
    hs_expr = f"Path({handshake_path!r})" if handshake_path else "None"
    return f'''"""Launch script executed on Origin 2027's UI thread by {START_APP_NAME}."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

from origin_mcp_bridge.server import start_bridge  # noqa: E402


def main() -> None:
    port = int(os.environ.get("ORIGIN_MCP_BRIDGE_PORT", "{port}"))
    handshake_override = os.environ.get("ORIGIN_MCP_BRIDGE_HANDSHAKE")
    hs_path = Path(handshake_override) if handshake_override else {hs_expr}
    info = start_bridge(port=port, handshake_path=hs_path)
    print(
        f"[origin-mcp] Bridge listening on {{info['host']}}:{{info['port']}} "
        f"(pid={{info['pid']}}, Origin={{info['origin_version']}})"
    )


if __name__ == "__main__":
    main()
'''


def _render_stop_script(*, handshake_path: str | None) -> str:
    hs_expr = f"Path({handshake_path!r})" if handshake_path else "default_bridge_handshake_path()"
    return f'''"""Stop script executed by {STOP_APP_NAME} to cleanly release Origin."""

from __future__ import annotations

import json
import os
import socket
import sys
import uuid
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parent
_START_APP_DIR = _APP_DIR.parent / {START_APP_NAME!r}
for _candidate in (_APP_DIR, _START_APP_DIR):
    if _candidate.is_dir() and str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

from origin_mcp_bridge.server import stop_bridge  # noqa: E402
from origin_mcp_bridge.wire import (  # noqa: E402
    PROTOCOL_VERSION,
    default_bridge_handshake_path,
    recv_frame,
    remove_handshake_safe,
    send_frame,
)


def _stop_via_rpc(hs_path: Path) -> bool:
    if not hs_path.is_file():
        return False
    try:
        info = json.loads(hs_path.read_text(encoding="utf-8"))
        with socket.create_connection((info["host"], int(info["port"])), timeout=2.0) as sock:
            sock.settimeout(2.0)
            send_frame(
                sock,
                {{
                    "protocol_version": PROTOCOL_VERSION,
                    "request_id": uuid.uuid4().hex,
                    "token": str(info["token"]),
                    "method": "stop_bridge",
                    "params": {{}},
                }},
            )
            resp = recv_frame(sock)
            return bool(resp.get("ok"))
    except Exception:
        remove_handshake_safe(hs_path)
        return False


def main() -> None:
    if stop_bridge():
        print("[origin-mcp] Bridge stopped cleanly in-process.")
        return
    hs_override = os.environ.get("ORIGIN_MCP_BRIDGE_HANDSHAKE")
    hs_path = Path(hs_override) if hs_override else {hs_expr}
    if _stop_via_rpc(hs_path):
        print("[origin-mcp] Bridge stopped cleanly via loopback RPC.")
    else:
        print("[origin-mcp] No active bridge found.")


if __name__ == "__main__":
    main()
'''


def _rewrite_bridge_imports(source: str) -> str:
    """Rewrite package imports so deployed bridge code is 100% self-contained in Origin."""
    return source.replace("from origin_mcp.bridge.", "from origin_mcp_bridge.")


def install_bridge_apps(
    apps_dir: Path,
    *,
    replace: bool = False,
    port: int = DEFAULT_BRIDGE_PORT,
    handshake_path: str | None = None,
) -> InstallResult:
    """Install clean-room Origin 2027 Start/Stop App folders into *apps_dir*.

    When ``replace=True``, removes any existing ``Origin MCP Bridge Start`` /
    ``Origin MCP Bridge Stop`` directories and legacy ``.opx`` files inside *apps_dir*
    before writing fresh self-contained files.
    """
    apps_dir.mkdir(parents=True, exist_ok=True)
    start_dir = apps_dir / START_APP_NAME
    stop_dir = apps_dir / STOP_APP_NAME
    legacy_opx_files = [
        apps_dir / f"{START_APP_NAME}.opx",
        apps_dir / f"{STOP_APP_NAME}.opx",
    ]

    existing = [p for p in (start_dir, stop_dir, *legacy_opx_files) if p.exists()]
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

    removed: list[Path] = []
    if replace:
        for path in existing:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            removed.append(path)

    bridge_src_dir = Path(__file__).resolve().parent
    created: list[Path] = []

    def _write_bytes(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        created.append(path)

    def _write_text(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
        created.append(path)

    # 1. Install Origin MCP Bridge Start
    start_dir.mkdir(parents=True, exist_ok=True)
    _write_bytes(
        start_dir / "package.ini",
        _render_package_ini(
            pkg_id=98701,
            name=START_APP_NAME,
            description="Start the clean-room Origin MCP TCP bridge on Origin's UI thread.",
        ),
    )
    _write_text(start_dir / "Launch.ogs", _render_start_ogs())
    _write_bytes(start_dir / "AppIcon.png", _make_minimal_png(32, 32, (26, 115, 232)))
    _write_text(
        start_dir / "start_bridge.py",
        _render_start_script(port=port, handshake_path=handshake_path),
    )

    pkg_dir = start_dir / "origin_mcp_bridge"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    for mod_name in _BRIDGE_MODULES:
        src_file = bridge_src_dir / mod_name
        rewritten = _rewrite_bridge_imports(src_file.read_text(encoding="utf-8"))
        _write_text(pkg_dir / mod_name, rewritten)

    # 2. Install Origin MCP Bridge Stop
    stop_dir.mkdir(parents=True, exist_ok=True)
    _write_bytes(
        stop_dir / "package.ini",
        _render_package_ini(
            pkg_id=98702,
            name=STOP_APP_NAME,
            description="Stop the clean-room Origin MCP TCP bridge cleanly before closing Origin.",
        ),
    )
    _write_text(stop_dir / "Launch.ogs", _render_stop_ogs())
    _write_bytes(stop_dir / "AppIcon.png", _make_minimal_png(32, 32, (217, 48, 37)))
    _write_text(
        stop_dir / "stop_bridge.py",
        _render_stop_script(handshake_path=handshake_path),
    )

    return InstallResult(
        apps_dir=apps_dir,
        start_app_dir=start_dir,
        stop_app_dir=stop_dir,
        removed_paths=removed,
        created_files=created,
    )
