"""Clean-room installer for the single-toggle Windows Origin 2027 App ("Origin MCP Bridge")."""

from __future__ import annotations

import base64
import contextlib
import math
import os
import shutil
import struct
import tempfile
import time
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from origin_mcp.bridge.autostart import prepare_autostart
from origin_mcp.bridge.installation import Installation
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
    to_origin_windows_path,
    verify_origin_apps_dir,
)
from origin_mcp.protocol import ErrorCode, OriginMCPError

APP_NAME = "Origin MCP Bridge"
APP_PKG_ID = 98700
# Legacy two-app names cleaned up automatically on `--replace`
START_APP_NAME = "Origin MCP Bridge Start"
STOP_APP_NAME = "Origin MCP Bridge Stop"
_BRIDGE_MODULES = ("__init__.py", "wire.py", "runtime.py", "dispatcher.py", "ux.py", "server.py")
_DT_NS = "urn:schemas-microsoft-com:datatypes"


@dataclass(frozen=True)
class InstallResult:
    """Summary of an Origin bridge App installation."""

    apps_dir: Path
    app_dir: Path
    opx_list_path: Path
    removed_paths: list[Path] = field(default_factory=list)
    created_files: list[Path] = field(default_factory=list)
    auto_start: bool | None = None
    startup_event_path: Path | None = None
    app_refreshed: bool = True
    startup_event_retained: bool | None = None


def _make_minimal_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Generate a valid solid-color RGB PNG using pure stdlib ``zlib`` + ``struct``."""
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


def _encode_rgba_png(width: int, height: int, rgba_rows: list[bytes]) -> bytes:
    """Encode 8-bit RGBA scanlines (color type 6) into a valid PNG byte buffer."""
    raw = b"".join(b"\x00" + row for row in rgba_rows)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, level=9))
        + _chunk(b"IEND", b"")
    )


def _sdf_rounded_box(
    px: float, py: float, cx: float, cy: float, hx: float, hy: float, r: float
) -> float:
    """Signed distance to an axis-aligned rounded rectangle (negative inside)."""
    qx = abs(px - cx) - (hx - r)
    qy = abs(py - cy) - (hy - r)
    outside = math.hypot(max(qx, 0.0), max(qy, 0.0))
    inside = min(max(qx, qy), 0.0)
    return outside + inside - r


def _sdf_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    """Unsigned distance from point ``(px, py)`` to line segment ``AB``."""
    ex, ey = bx - ax, by - ay
    wx, wy = px - ax, py - ay
    denom = ex * ex + ey * ey
    t = max(0.0, min(1.0, (wx * ex + wy * ey) / denom)) if denom > 0 else 0.0
    return math.hypot(wx - ex * t, wy - ey * t)


def _blend_over(
    dst: tuple[float, float, float, float],
    src_rgb: tuple[float, float, float],
    src_a: float,
) -> tuple[float, float, float, float]:
    """Porter-Duff source-over alpha compositing in straight float channels."""
    if src_a <= 0.0:
        return dst
    dr, dg, db, da = dst
    out_a = src_a + da * (1.0 - src_a)
    if out_a <= 1e-6:
        return (0.0, 0.0, 0.0, 0.0)
    inv = 1.0 - src_a
    out_r = (src_rgb[0] * src_a + dr * da * inv) / out_a
    out_g = (src_rgb[1] * src_a + dg * da * inv) / out_a
    out_b = (src_rgb[2] * src_a + db * da * inv) / out_a
    return (out_r, out_g, out_b, out_a)


def _power_glyph_dist(gx: float, gy: float) -> float:
    """Signed distance (64x64 normalized coords) to the centered power-toggle symbol."""
    ring_cx, ring_cy = 32.0, 32.8
    ring_r = 12.6
    stroke_half = 2.35
    gap_angle = 0.68  # radians (~39 deg half-gap at top)

    d_stem = _sdf_segment(gx, gy, ring_cx, 16.4, ring_cx, 29.0) - stroke_half
    ang = math.atan2(gy - ring_cy, gx - ring_cx)
    delta_top = abs((ang + math.pi / 2.0 + math.pi) % (2.0 * math.pi) - math.pi)
    if delta_top >= gap_angle:
        d_arc = abs(math.hypot(gx - ring_cx, gy - ring_cy) - ring_r) - stroke_half
    else:
        ax1 = ring_cx + ring_r * math.sin(gap_angle)
        ay1 = ring_cy - ring_r * math.cos(gap_angle)
        ax2 = ring_cx - ring_r * math.sin(gap_angle)
        ay2 = ring_cy - ring_r * math.cos(gap_angle)
        d_arc = min(math.hypot(gx - ax1, gy - ay1), math.hypot(gx - ax2, gy - ay2)) - stroke_half
    return min(d_stem, d_arc)


def _make_bridge_icon_png(*, size: int = 64) -> bytes:
    """Render a 4x supersampled anti-aliased RGBA PNG icon using pure stdlib.

    Sleek 64x64 rounded blue-teal badge with scientific spectrum curve motif and crisp
    centered white power-toggle symbol for Origin's Apps Gallery.
    """
    ss = 4
    inv_ss = 1.0 / ss
    inv_samples = 1.0 / (ss * ss)

    top_rgb = (21.0, 101.0, 192.0)  # #1565C0 scientific royal blue
    bot_rgb = (13.0, 148.0, 136.0)  # #0D9488 scientific teal

    scale = size / 64.0
    cx = 32.0 * scale
    cy = 31.2 * scale
    half = 26.5 * scale
    radius = 13.5 * scale

    rows: list[bytes] = []
    for y in range(size):
        row = bytearray(size * 4)
        for x in range(size):
            acc_r = 0.0
            acc_g = 0.0
            acc_b = 0.0
            acc_a = 0.0
            for sy in range(ss):
                py = y + (sy + 0.5) * inv_ss
                ny = py / scale
                for sx in range(ss):
                    px = x + (sx + 0.5) * inv_ss
                    nx = px / scale

                    pixel: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 0.0)

                    # 1. Soft drop shadow underneath badge
                    d_shadow = (
                        _sdf_rounded_box(px, py - 2.0 * scale, cx, cy, half, half, radius) / scale
                    )
                    if d_shadow < 4.0:
                        sh_a = max(0.0, min(1.0, (4.0 - d_shadow) / 4.5))
                        pixel = _blend_over(pixel, (10.0, 20.0, 35.0), 0.24 * sh_a * sh_a)

                    # 2. Main rounded-square badge body with royal-blue -> teal gradient
                    d_badge = _sdf_rounded_box(px, py, cx, cy, half, half, radius) / scale
                    if d_badge <= 0.0:
                        t = max(0.0, min(1.0, (ny - 5.0) / 53.0))
                        t_diag = max(0.0, min(1.0, 0.78 * t + 0.22 * ((nx - 5.0) / 53.0)))
                        br = top_rgb[0] * (1.0 - t_diag) + bot_rgb[0] * t_diag
                        bg = top_rgb[1] * (1.0 - t_diag) + bot_rgb[1] * t_diag
                        bb = top_rgb[2] * (1.0 - t_diag) + bot_rgb[2] * t_diag
                        pixel = _blend_over(pixel, (br, bg, bb), 1.0)

                        # Top-left soft specular sheen
                        dist_sheen = math.hypot((nx - 20.0) / 30.0, (ny - 15.0) / 24.0)
                        if dist_sheen < 1.0:
                            pixel = _blend_over(
                                pixel, (255.0, 255.0, 255.0), (1.0 - dist_sheen) ** 2 * 0.16
                            )

                        # Crisp 1.3 px inner highlight rim
                        if d_badge > -1.35:
                            pixel = _blend_over(
                                pixel, (255.0, 255.0, 255.0), 0.30 * (1.0 - 0.55 * t)
                            )

                        # 3. Delicate scientific spectrum curve motif in lower band
                        if 11.5 <= nx <= 52.5:
                            curve_y = (
                                48.0
                                - 8.5 * math.exp(-(((nx - 20.5) / 5.8) ** 2))
                                - 5.2 * math.exp(-(((nx - 43.0) / 5.2) ** 2))
                            )
                            if abs(ny - curve_y) < 1.1:
                                pixel = _blend_over(pixel, (255.0, 255.0, 255.0), 0.28)
                            elif abs(ny - 49.5) < 0.65:
                                pixel = _blend_over(pixel, (255.0, 255.0, 255.0), 0.20)

                        # 4. Crisp centered power-toggle glyph (open ring + top stem)
                        d_sh = _power_glyph_dist(nx, ny - 1.3)
                        if d_sh <= 1.2:
                            sh = max(0.0, min(1.0, (1.2 - d_sh) / 2.2))
                            pixel = _blend_over(pixel, (8.0, 35.0, 60.0), 0.28 * sh)

                        d_fg = _power_glyph_dist(nx, ny)
                        if d_fg <= 0.0:
                            pixel = _blend_over(pixel, (255.0, 255.0, 255.0), 0.98)

                    pa = pixel[3]
                    acc_r += pixel[0] * pa
                    acc_g += pixel[1] * pa
                    acc_b += pixel[2] * pa
                    acc_a += pa

            avg_a = acc_a * inv_samples
            idx = x * 4
            if avg_a > 1e-6:
                row[idx] = max(0, min(255, round(acc_r * inv_samples / avg_a)))
                row[idx + 1] = max(0, min(255, round(acc_g * inv_samples / avg_a)))
                row[idx + 2] = max(0, min(255, round(acc_b * inv_samples / avg_a)))
                row[idx + 3] = max(0, min(255, round(avg_a * 255.0)))
        rows.append(bytes(row))

    return _encode_rgba_png(size, size, rows)


def _render_package_ini(*, pkg_id: int, name: str, description: str) -> bytes:
    """Render an Origin 2027-compatible UTF-16LE (with explicit BOM) ``package.ini`` manifest."""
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
        "ShowApp=1\r\n"
        "\r\n"
        "[AppEnable]\r\n"
        "Always=1\r\n"
        "Graph=1\r\n"
        "Workbook=1\r\n"
        "Matrixbook=1\r\n"
        "Image=1\r\n"
        "Layout=1\r\n"
    )
    return b"\xff\xfe" + content.encode("utf-16-le")


def _render_toggle_ogs() -> str:
    return f'[Main]\r\n    run -pyf "%@A{APP_NAME}\\toggle_bridge.py";\r\n'


def _normalize_windows_handshake(handshake_path: str | None) -> str | None:
    """Normalize a user-provided handshake path to canonical Windows format for embedded scripts."""
    if not handshake_path:
        return None
    return to_origin_windows_path(handshake_path)


def _render_toggle_script(*, port: int, windows_handshake_path: str | None) -> str:
    hs_expr = f"Path({windows_handshake_path!r})" if windows_handshake_path else "None"
    return f'''"""Single-toggle Origin 2027 App script for {APP_NAME}.

ZERO print() calls so Origin's Script Window never pops open.
All diagnostics are written to ``bridge.log``, and user feedback uses native
Windows ``MessageBoxW`` and an Origin-owned floating ``MCP ON`` status pill.
Strictly isolated per Origin PID so clicking one Origin window NEVER affects another.
"""

from __future__ import annotations

import importlib
import json
import os
import socket
import sys
import traceback
import uuid
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

import origin_mcp_bridge.server as _srv  # noqa: E402
import origin_mcp_bridge.ux as _ux  # noqa: E402
import origin_mcp_bridge.wire as _wire  # noqa: E402


def _maybe_reload_bridge() -> None:
    """Reload updated bridge modules when no bridge is currently active in-process."""
    active = _srv.get_active_bridge()
    if active is not None and active.is_running:
        return
    for mod_name in (
        "origin_mcp_bridge.wire",
        "origin_mcp_bridge.runtime",
        "origin_mcp_bridge.dispatcher",
        "origin_mcp_bridge.ux",
        "origin_mcp_bridge.server",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            importlib.reload(mod)


def _format_project_label(project_path: str) -> str:
    fmt = getattr(_ux, "format_project_display_name", None)
    if callable(fmt):
        return str(fmt(project_path))
    if project_path:
        return Path(project_path).name
    return "(untitled)"


def _stop_via_rpc(hs_path: Path, *, expected_pid: int) -> dict[str, object] | None:
    """Stop a same-PID bridge via loopback RPC. Never touches another Origin PID."""
    if not hs_path.is_file():
        return None
    try:
        info = json.loads(hs_path.read_text(encoding="utf-8"))
        if not isinstance(info, dict):
            return None
        file_pid = int(info.get("pid", -1))
        if file_pid != expected_pid:
            return None
        host = str(info["host"])
        port = int(info["port"])
        token = str(info["token"])
    except Exception:
        return None

    try:
        with socket.create_connection((host, port), timeout=1.5) as sock:
            sock.settimeout(1.5)
            _wire.send_frame(
                sock,
                {{
                    "protocol_version": _wire.PROTOCOL_VERSION,
                    "request_id": uuid.uuid4().hex,
                    "token": token,
                    "method": "stop_bridge",
                    "params": {{}},
                }},
            )
            resp = _wire.recv_frame(sock)
            if bool(resp.get("ok")):
                return info
            return None
    except Exception:
        remove_fn = getattr(_wire, "remove_handshake_if_owned", None)
        if callable(remove_fn):
            remove_fn(hs_path, expected_pid=expected_pid, expected_token=token)
        return None


def main() -> None:
    current_pid = os.getpid()
    hs_override = (os.environ.get("ORIGIN_MCP_BRIDGE_HANDSHAKE") or "").strip()
    hs_path = Path(hs_override) if hs_override else {hs_expr}

    try:
        # 1. If already running in THIS Origin process, toggle OFF cleanly (legacy-safe).
        active = _srv.get_active_bridge()
        if active is not None:
            if active.is_running:
                # In automatic mode the Gallery button is informational/no-op.
                if getattr(active, "automatic", False):
                    return
                stopped_port = active.port
                stopped_pid = int(getattr(active, "pid", current_pid))
                get_proj = getattr(active, "get_live_project_info", None)
                if callable(get_proj):
                    proj_label, _ = get_proj()
                else:
                    proj_label = _format_project_label("")
                _srv.stop_bridge()
                _ux.append_bridge_log(
                    f"Bridge toggled OFF (in-process, port={{stopped_port}}, "
                    f"project={{proj_label}})."
                )
                _ux.show_message_box(
                    "{APP_NAME}",
                    "Origin MCP Bridge 已停止\\n\\n"
                    f"• 当前项目：{{proj_label}}\\n"
                    f"• 实例：PID {{stopped_pid}} · 端口 {{stopped_port}}\\n\\n"
                    "现在可以安全关闭当前 Origin 窗口。",
                )
                return
            _srv.stop_bridge()

        # Reload updated modules BEFORE resolving v0.2.0+ attributes from _wire / _ux.
        _maybe_reload_bridge()
        default_inst_fn = getattr(_wire, "default_bridge_instance_path", None)
        if hs_path is not None:
            effective_hs = hs_path
        elif callable(default_inst_fn):
            effective_hs = Path(default_inst_fn(pid=current_pid))
        else:
            effective_hs = Path(_wire.default_bridge_handshake_path())

        port = _wire.validate_bridge_port(os.environ.get("ORIGIN_MCP_BRIDGE_PORT", "{port}"))

        # 2. Same-PID loopback fallback ONLY (verifies pid == os.getpid() before connecting).
        stopped_info = _stop_via_rpc(effective_hs, expected_pid=current_pid)
        if stopped_info is not None:
            stopped_port = int(stopped_info.get("port", 0))
            proj_label = _format_project_label(
                str(stopped_info.get("initial_project_path") or "")
            )
            _ux.append_bridge_log(
                f"Bridge toggled OFF (same-PID loopback RPC, port={{stopped_port}})."
            )
            _ux.show_message_box(
                "{APP_NAME}",
                "Origin MCP Bridge 已停止\\n\\n"
                f"• 当前项目：{{proj_label}}\\n"
                f"• 实例：PID {{current_pid}} · 端口 {{stopped_port}}\\n\\n"
                "现在可以安全关闭当前 Origin 窗口。",
            )
            return

        # 3. Not running in this Origin window -> toggle ON with reloaded modules!
        info = _srv.start_bridge(
            port=port,
            handshake_path=hs_path,
        )
        bound_port = int(info["port"])
        bound_pid = int(info["pid"])
        proj_label = _format_project_label(str(info.get("initial_project_path") or ""))
        _ux.append_bridge_log(
            f"Bridge toggled ON on {{info['host']}}:{{bound_port}} "
            f"(pid={{bound_pid}}, Origin={{info['origin_version']}}, project={{proj_label}})."
        )
        _ux.show_message_box(
            "{APP_NAME}",
            "Origin MCP Bridge 已启动\\n\\n"
            f"• 当前项目：{{proj_label}}\\n"
            f"• 实例：PID {{bound_pid}} · 端口 {{bound_port}}\\n"
            "• 右上角已显示可拖动的「MCP ON」浮标（右键可查看项目/PID 并停止当前窗口 Bridge）\\n"
            "• 再次点击 Origin MCP Bridge 图标或右键浮标即可停止当前窗口 Bridge",
        )
    except Exception as exc:
        _ux.append_bridge_log(f"Toggle error: {{exc}}\\n{{traceback.format_exc()}}")
        _ux.show_message_box(
            "{APP_NAME} — Error",
            f"Origin MCP Bridge 操作失败：\\n{{exc}}\\n\\n详见 bridge.log",
            is_error=True,
        )


if __name__ == "__main__":
    main()
'''


def _render_autostart_script(*, port: int) -> str:
    # Separate silent startup entry point; never invokes the toggle stop path.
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


def _encode_opx_file_list(relative_win_paths: list[str]) -> str:
    """Encode relative Windows paths into Origin's double-null-terminated base64 blob."""
    blob = "\x00".join(relative_win_paths).encode("utf-8") + b"\x00\x00"
    return base64.b64encode(blob).decode("ascii")


def _build_opx_package_element(
    *,
    pkg_id: int,
    name: str,
    description: str,
    relative_files: list[str],
) -> ET.Element:
    """Build an Origin 2027 ``OPXList.xml`` ``<Package>`` element matching OriginLab's schema."""
    outer = ET.Element(
        "Package",
        {
            "Label": name,
            "PkgID": str(pkg_id),
            "PkgPro": "0",
            "Pkg0": "0",
            "Pkg1": "0",
        },
    )

    inner_pkg = ET.SubElement(
        outer, "Package", {"NodeID": "268435456", "DataID": "501", "Branch": "1"}
    )
    ET.SubElement(
        inner_pkg,
        "Type",
        {"NodeID": "13", "Combo": "None|App|Graph Template|Book Template", "DataID": "41"},
    ).text = "1"
    ET.SubElement(inner_pkg, "Name", {"NodeID": "11", "DataID": "2"}).text = name
    ET.SubElement(inner_pkg, "Description", {"NodeID": "11", "DataID": "3"}).text = description
    ET.SubElement(inner_pkg, "Version", {"NodeID": "11", "DataID": "4"}).text = BRIDGE_VERSION
    ET.SubElement(inner_pkg, "Author", {"NodeID": "11", "DataID": "5"}).text = "origin-mcp"
    ET.SubElement(inner_pkg, "License", {"NodeID": "11", "DataID": "61"}).text = "MIT"
    ET.SubElement(inner_pkg, "FileName", {"NodeID": "11", "DataID": "32"}).text = name.replace(
        " ", "_"
    )

    ET.SubElement(outer, "OriginVerReq", {"NodeID": "11", "DataID": "1"}).text = "10.30"
    ET.SubElement(outer, "OriginProReq", {"NodeID": "10", "DataID": "36"}).text = "0"
    ET.SubElement(outer, "Category", {"NodeID": "11", "DataID": "43"}).text = "Automation"

    app = ET.SubElement(outer, "App", {"NodeID": "268435456", "DataID": "503"})
    ET.SubElement(app, "Icon", {"NodeID": "11", "DataID": "15"}).text = "AppIcon.png"
    ET.SubElement(app, "LaunchScript", {"NodeID": "11", "DataID": "16"}).text = "Launch.ogs"

    enable_wnd = ET.SubElement(app, "EnableByWnd", {"NodeID": "268435456", "DataID": "504"})
    ET.SubElement(enable_wnd, "EnableAlways", {"NodeID": "10", "DataID": "30"}).text = "1"
    ET.SubElement(enable_wnd, "EnableByGraph", {"NodeID": "10", "DataID": "26"}).text = "1"
    ET.SubElement(enable_wnd, "EnableByWBook", {"NodeID": "10", "DataID": "24"}).text = "1"
    ET.SubElement(enable_wnd, "EnableByMBook", {"NodeID": "10", "DataID": "25"}).text = "1"
    ET.SubElement(enable_wnd, "EnableByImage", {"NodeID": "10", "DataID": "29"}).text = "1"
    ET.SubElement(enable_wnd, "EnableByExcel", {"NodeID": "10", "DataID": "27"}).text = "0"
    ET.SubElement(enable_wnd, "EnableByLayout", {"NodeID": "10", "DataID": "28"}).text = "1"

    enable_lt = ET.SubElement(app, "EnableByLabTalk", {"NodeID": "268435456", "DataID": "505"})
    ET.SubElement(enable_lt, "EnableByLTExpHint", {"NodeID": "11", "DispFormat": "167854080"})
    ET.SubElement(enable_lt, "EnableByLTExp", {"NodeID": "11", "DataID": "31"})

    ET.SubElement(app, "AppFolder", {"NodeID": "11", "DataID": "17"}).text = name
    ET.SubElement(app, "Localization", {"NodeID": "10", "DataID": "49"}).text = "0"
    ET.SubElement(app, "ShowApp", {"NodeID": "10", "DataID": "50"}).text = "1"

    toolbar = ET.SubElement(outer, "Toolbar", {"NodeID": "268435456", "DataID": "502", "Use": "0"})
    ET.SubElement(toolbar, "File", {"NodeID": "11", "DataID": "6"})
    ET.SubElement(toolbar, "CreateToolbar", {"NodeID": "10", "DataID": "9"}).text = "0"

    ET.SubElement(outer, "EncryptCode", {"NodeID": "10", "DataID": "35"}).text = "0"
    ET.SubElement(outer, "LZ4Compression", {"NodeID": "10", "DataID": "40"}).text = "0"

    file_list = ET.SubElement(
        outer,
        "FileNameList",
        {
            "TypeID": "65543",
            "BlobArrElementaryType": "8",
            f"{{{_DT_NS}}}dt": "bin.base64",
        },
    )
    file_list.text = _encode_opx_file_list(relative_files)
    return outer


def _upsert_opx_list_xml(apps_dir: Path, *, app_files: list[Path]) -> Path:
    """Atomically upsert the single ``Origin MCP Bridge`` entry and remove legacy Start/Stop."""
    ET.register_namespace("dt", _DT_NS)
    opx_path = apps_dir / "OPXList.xml"

    if opx_path.is_file():
        try:
            tree = ET.parse(opx_path)
            root = tree.getroot()
        except ET.ParseError as exc:
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                f"Existing OPXList.xml at '{opx_path}' is malformed XML: {exc}",
                details={"opx_list_path": str(opx_path)},
            ) from exc
    else:
        root = ET.Element("OriginStorage")
        tree = ET.ElementTree(root)

    managed_labels = {APP_NAME, START_APP_NAME, STOP_APP_NAME}
    for existing in list(root.findall("Package")):
        if existing.attrib.get("Label") in managed_labels:
            root.remove(existing)

    rel_files = sorted(str(f.relative_to(apps_dir)).replace("/", "\\") for f in app_files)
    root.append(
        _build_opx_package_element(
            pkg_id=APP_PKG_ID,
            name=APP_NAME,
            description=(
                "Toggle the clean-room Origin MCP TCP bridge ON/OFF on Origin's UI thread."
            ),
            relative_files=rel_files,
        )
    )

    ET.indent(tree, space="\t")
    body = ET.tostring(root, encoding="unicode").replace("\r\n", "\n").replace("\n", "\r\n")
    xml_bytes = f'<?xml version="1.0"?>\r\n{body}\r\n'.encode()

    fd, tmp_name = tempfile.mkstemp(prefix=".OPXList-", suffix=".tmp", dir=str(apps_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(xml_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        replace_file_with_retry(tmp_path, opx_path)
    except OSError as exc:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            f"Failed to update OPXList.xml at '{opx_path}': {exc}",
            details={"opx_list_path": str(opx_path)},
            hint=(
                "Stop Origin MCP Bridge or close Origin before re-running install-bridge --replace."
            ),
        ) from exc
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    return opx_path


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
    """Install the single-toggle ``Origin MCP Bridge`` App and update ``OPXList.xml``.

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
    if auto_start is True:
        if handshake_path or (os.environ.get("ORIGIN_MCP_BRIDGE_HANDSHAKE") or "").strip():
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                "Automatic Bridge startup requires per-PID discovery, not a fixed handshake.",
                hint="Remove --handshake and ORIGIN_MCP_BRIDGE_HANDSHAKE from the installer "
                "and MCP client configuration before enabling auto-start.",
            )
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
    win_handshake = _normalize_windows_handshake(handshake_path)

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
    _write_bytes(
        app_dir / "package.ini",
        _render_package_ini(
            pkg_id=APP_PKG_ID,
            name=APP_NAME,
            description=(
                "Toggle the clean-room Origin MCP TCP bridge ON/OFF on Origin's UI thread."
            ),
        ),
    )
    _write_text(app_dir / "Launch.ogs", _render_toggle_ogs())
    _write_bytes(app_dir / "AppIcon.png", _make_bridge_icon_png(size=64))
    _write_text(
        app_dir / "toggle_bridge.py",
        _render_toggle_script(port=port, windows_handshake_path=win_handshake),
    )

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

    opx_list_path = _upsert_opx_list_xml(apps_dir, app_files=created)
    if startup_plan is not None:
        startup_plan.apply()

    return InstallResult(
        apps_dir=apps_dir,
        app_dir=app_dir,
        opx_list_path=opx_list_path,
        removed_paths=removed,
        created_files=[*created, opx_list_path],
        auto_start=auto_start,
        startup_event_path=startup_plan.event if startup_plan is not None else None,
    )
