"""Clean-room installer for Windows Origin 2027 App folders (Start & Stop) + OPXList.xml."""

from __future__ import annotations

import base64
import contextlib
import math
import os
import shutil
import struct
import tempfile
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from origin_mcp.bridge.wire import BRIDGE_VERSION, DEFAULT_BRIDGE_PORT
from origin_mcp.protocol import ErrorCode, OriginMCPError
from origin_mcp.wsl_path import is_windows_path, wsl_to_windows_path

START_APP_NAME = "Origin MCP Bridge Start"
STOP_APP_NAME = "Origin MCP Bridge Stop"
START_PKG_ID = 98701
STOP_PKG_ID = 98702
_BRIDGE_MODULES = ("__init__.py", "wire.py", "runtime.py", "dispatcher.py", "server.py")
_DT_NS = "urn:schemas-microsoft-com:datatypes"


@dataclass(frozen=True)
class InstallResult:
    """Summary of an Origin bridge App installation."""

    apps_dir: Path
    start_app_dir: Path
    stop_app_dir: Path
    opx_list_path: Path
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


def _sdf_triangle(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
) -> float:
    """Exact signed distance to a 2D triangle (negative inside)."""
    verts = ((ax, ay, bx, by), (bx, by, cx, cy), (cx, cy, ax, ay))
    min_dist_sq = float("inf")
    winding_sign = -1.0
    # Compute signed area orientation so winding is consistent.
    area = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)
    orient = 1.0 if area >= 0.0 else -1.0
    all_inside = True
    for x0, y0, x1, y1 in verts:
        ex, ey = x1 - x0, y1 - y0
        wx, wy = px - x0, py - y0
        denom = ex * ex + ey * ey
        t = max(0.0, min(1.0, (wx * ex + wy * ey) / denom)) if denom > 0 else 0.0
        dx, dy = wx - ex * t, wy - ey * t
        dist_sq = dx * dx + dy * dy
        if dist_sq < min_dist_sq:
            min_dist_sq = dist_sq
        cross = (ex * wy - ey * wx) * orient
        if cross < 0.0:
            all_inside = False
    winding_sign = -1.0 if all_inside else 1.0
    return winding_sign * math.sqrt(min_dist_sq)


def _blend_over(
    dst: tuple[float, float, float, float],
    src_rgb: tuple[float, float, float],
    src_a: float,
) -> tuple[float, float, float, float]:
    """Porter-Duff source-over alpha compositing in straight float channels (0..255, alpha 0..1)."""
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


def _make_bridge_icon_png(kind: Literal["start", "stop"], *, size: int = 64) -> bytes:
    """Render a 4x supersampled anti-aliased 64x64 RGBA PNG App icon using pure stdlib."""
    ss = 4
    inv_ss = 1.0 / ss
    inv_samples = 1.0 / (ss * ss)

    # Palette definitions (top_rgb -> bottom_rgb)
    if kind == "start":
        top_rgb = (21.0, 101.0, 192.0)  # #1565C0 scientific royal blue
        bot_rgb = (13.0, 148.0, 136.0)  # #0D9488 scientific teal
    else:
        top_rgb = (198.0, 40.0, 40.0)  # #C62828 crimson red
        bot_rgb = (229.0, 57.0, 53.0)  # #E53935 coral red

    # Badge geometry in 64x64 logical space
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
                # Normalize to 64x64 design coordinates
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

                    # 2. Main rounded-square badge body with smooth gradient & top-left sheen
                    d_badge = _sdf_rounded_box(px, py, cx, cy, half, half, radius) / scale
                    if d_badge <= 0.0:
                        t = max(0.0, min(1.0, (ny - 5.0) / 53.0))
                        # Subtle diagonal shift for richness
                        t_diag = max(0.0, min(1.0, 0.78 * t + 0.22 * ((nx - 5.0) / 53.0)))
                        br = top_rgb[0] * (1.0 - t_diag) + bot_rgb[0] * t_diag
                        bg = top_rgb[1] * (1.0 - t_diag) + bot_rgb[1] * t_diag
                        bb = top_rgb[2] * (1.0 - t_diag) + bot_rgb[2] * t_diag
                        pixel = _blend_over(pixel, (br, bg, bb), 1.0)

                        # Soft radial sheen in upper-left quadrant
                        dist_sheen = math.hypot((nx - 20.0) / 30.0, (ny - 15.0) / 24.0)
                        if dist_sheen < 1.0:
                            sheen = (1.0 - dist_sheen) ** 2 * 0.16
                            pixel = _blend_over(pixel, (255.0, 255.0, 255.0), sheen)

                        # Subtle 1.2 px inner highlight rim
                        if d_badge > -1.35:
                            rim_a = 0.30 * (1.0 - 0.55 * t)
                            pixel = _blend_over(pixel, (255.0, 255.0, 255.0), rim_a)

                        # 3. Background scientific motif inside badge
                        if kind == "start":
                            # Subtle scientific spectrum curve + baseline across lower half
                            if 11.5 <= nx <= 52.5:
                                curve_y = (
                                    47.5
                                    - 9.5 * math.exp(-(((nx - 21.0) / 6.2) ** 2))
                                    - 5.5 * math.exp(-(((nx - 42.5) / 5.5) ** 2))
                                )
                                if abs(ny - curve_y) < 1.15:
                                    pixel = _blend_over(pixel, (255.0, 255.0, 255.0), 0.30)
                                elif abs(ny - 49.0) < 0.7:
                                    pixel = _blend_over(pixel, (255.0, 255.0, 255.0), 0.22)
                        else:
                            # Subtle translucent circular ring accent behind Stop square
                            ring_d = abs(math.hypot(nx - 32.0, ny - 31.2) - 18.5)
                            if ring_d < 1.1:
                                pixel = _blend_over(pixel, (255.0, 255.0, 255.0), 0.22)

                        # 4. Crisp foreground symbol with subtle shadow
                        if kind == "start":
                            # Optically centered-right rounded Play triangle
                            d_play_sh = (
                                _sdf_triangle(nx, ny - 1.3, 24.5, 18.5, 24.5, 43.9, 46.2, 31.2)
                                - 1.4
                            )
                            if d_play_sh <= 1.2:
                                sh = max(0.0, min(1.0, (1.2 - d_play_sh) / 2.2))
                                pixel = _blend_over(pixel, (8.0, 35.0, 60.0), 0.28 * sh)

                            d_play = _sdf_triangle(nx, ny, 24.5, 18.5, 24.5, 43.9, 46.2, 31.2) - 1.4
                            if d_play <= 0.0:
                                pixel = _blend_over(pixel, (255.0, 255.0, 255.0), 0.98)
                        else:
                            # Centered crisp rounded Stop square
                            d_sq_sh = _sdf_rounded_box(nx, ny - 1.3, 32.0, 31.2, 11.2, 11.2, 3.6)
                            if d_sq_sh <= 1.2:
                                sh = max(0.0, min(1.0, (1.2 - d_sq_sh) / 2.2))
                                pixel = _blend_over(pixel, (80.0, 10.0, 10.0), 0.28 * sh)

                            d_sq = _sdf_rounded_box(nx, ny, 32.0, 31.2, 11.2, 11.2, 3.6)
                            if d_sq <= 0.0:
                                pixel = _blend_over(pixel, (255.0, 255.0, 255.0), 0.98)

                    # Premultiply for accurate supersampled box filtering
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


def _render_start_ogs() -> str:
    return f'[Main]\r\n    run -pyf "%@A{START_APP_NAME}\\start_bridge.py";\r\n'


def _render_stop_ogs() -> str:
    return f'[Main]\r\n    run -pyf "%@A{STOP_APP_NAME}\\stop_bridge.py";\r\n'


def _normalize_windows_handshake(handshake_path: str | None) -> str | None:
    """Normalize a user-provided handshake path to Windows format for embedded Windows scripts."""
    if not handshake_path:
        return None
    if is_windows_path(handshake_path):
        return handshake_path
    return wsl_to_windows_path(handshake_path)


def _render_start_script(*, port: int, windows_handshake_path: str | None) -> str:
    hs_expr = f"Path({windows_handshake_path!r})" if windows_handshake_path else "None"
    return f'''"""Launch script executed on Origin 2027's UI thread by {START_APP_NAME}."""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

_APP_DIR = Path(__file__).resolve().parent
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

import origin_mcp_bridge.server as _srv  # noqa: E402


def _maybe_reload_bridge() -> None:
    """Reload updated bridge modules when no bridge is currently active in-process."""
    if _srv.get_active_bridge() is not None:
        return
    for mod_name in (
        "origin_mcp_bridge.wire",
        "origin_mcp_bridge.runtime",
        "origin_mcp_bridge.dispatcher",
        "origin_mcp_bridge.server",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            importlib.reload(mod)


def main() -> None:
    _maybe_reload_bridge()
    port = int(os.environ.get("ORIGIN_MCP_BRIDGE_PORT", "{port}"))
    handshake_override = os.environ.get("ORIGIN_MCP_BRIDGE_HANDSHAKE")
    hs_path = Path(handshake_override) if handshake_override else {hs_expr}
    info = _srv.start_bridge(port=port, handshake_path=hs_path)
    print(
        f"[origin-mcp] Bridge listening on {{info['host']}}:{{info['port']}} "
        f"(pid={{info['pid']}}, Origin={{info['origin_version']}})"
    )


if __name__ == "__main__":
    main()
'''


def _render_stop_script(*, windows_handshake_path: str | None) -> str:
    hs_expr = (
        f"Path({windows_handshake_path!r})"
        if windows_handshake_path
        else "default_bridge_handshake_path()"
    )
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


def _upsert_opx_list_xml(
    apps_dir: Path,
    *,
    start_files: list[Path],
    stop_files: list[Path],
) -> Path:
    """Atomically upsert Start & Stop App entries in ``OPXList.xml``."""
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

    managed_labels = {START_APP_NAME, STOP_APP_NAME}
    for existing in list(root.findall("Package")):
        if existing.attrib.get("Label") in managed_labels:
            root.remove(existing)

    def _rel_win(files: list[Path]) -> list[str]:
        rels = [str(f.relative_to(apps_dir)).replace("/", "\\") for f in files]
        return sorted(rels)

    root.append(
        _build_opx_package_element(
            pkg_id=START_PKG_ID,
            name=START_APP_NAME,
            description="Start the clean-room Origin MCP TCP bridge on Origin's UI thread.",
            relative_files=_rel_win(start_files),
        )
    )
    root.append(
        _build_opx_package_element(
            pkg_id=STOP_PKG_ID,
            name=STOP_APP_NAME,
            description="Stop the clean-room Origin MCP TCP bridge cleanly before closing Origin.",
            relative_files=_rel_win(stop_files),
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
        os.replace(tmp_path, opx_path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    return opx_path


def install_bridge_apps(
    apps_dir: Path,
    *,
    replace: bool = False,
    port: int = DEFAULT_BRIDGE_PORT,
    handshake_path: str | None = None,
) -> InstallResult:
    """Install clean-room Origin 2027 Start/Stop App folders and update ``OPXList.xml``.

    When ``replace=True``, removes any existing ``Origin MCP Bridge Start`` /
    ``Origin MCP Bridge Stop`` directories and legacy ``.opx`` files inside *apps_dir*
    before writing fresh self-contained files and atomically updating ``OPXList.xml``.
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

    win_handshake = _normalize_windows_handshake(handshake_path)

    removed: list[Path] = []
    if replace:
        for path in existing:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
            removed.append(path)

    bridge_src_dir = Path(__file__).resolve().parent
    start_created: list[Path] = []
    stop_created: list[Path] = []

    def _write_bytes(path: Path, data: bytes, bucket: list[Path]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        bucket.append(path)

    def _write_text(path: Path, text: str, bucket: list[Path]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="")
        bucket.append(path)

    # 1. Install Origin MCP Bridge Start
    start_dir.mkdir(parents=True, exist_ok=True)
    _write_bytes(
        start_dir / "package.ini",
        _render_package_ini(
            pkg_id=START_PKG_ID,
            name=START_APP_NAME,
            description="Start the clean-room Origin MCP TCP bridge on Origin's UI thread.",
        ),
        start_created,
    )
    _write_text(start_dir / "Launch.ogs", _render_start_ogs(), start_created)
    _write_bytes(start_dir / "AppIcon.png", _make_bridge_icon_png("start"), start_created)
    _write_text(
        start_dir / "start_bridge.py",
        _render_start_script(port=port, windows_handshake_path=win_handshake),
        start_created,
    )

    pkg_dir = start_dir / "origin_mcp_bridge"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    for mod_name in _BRIDGE_MODULES:
        src_file = bridge_src_dir / mod_name
        rewritten = _rewrite_bridge_imports(src_file.read_text(encoding="utf-8"))
        _write_text(pkg_dir / mod_name, rewritten, start_created)

    # 2. Install Origin MCP Bridge Stop
    stop_dir.mkdir(parents=True, exist_ok=True)
    _write_bytes(
        stop_dir / "package.ini",
        _render_package_ini(
            pkg_id=STOP_PKG_ID,
            name=STOP_APP_NAME,
            description="Stop the clean-room Origin MCP TCP bridge cleanly before closing Origin.",
        ),
        stop_created,
    )
    _write_text(stop_dir / "Launch.ogs", _render_stop_ogs(), stop_created)
    _write_bytes(stop_dir / "AppIcon.png", _make_bridge_icon_png("stop"), stop_created)
    _write_text(
        stop_dir / "stop_bridge.py",
        _render_stop_script(windows_handshake_path=win_handshake),
        stop_created,
    )

    # 3. Atomically update OPXList.xml so Origin 2027 Apps Gallery discovers both Apps cleanly
    opx_list_path = _upsert_opx_list_xml(
        apps_dir,
        start_files=start_created,
        stop_files=stop_created,
    )

    return InstallResult(
        apps_dir=apps_dir,
        start_app_dir=start_dir,
        stop_app_dir=stop_dir,
        opx_list_path=opx_list_path,
        removed_paths=removed,
        created_files=[*start_created, *stop_created, opx_list_path],
    )
