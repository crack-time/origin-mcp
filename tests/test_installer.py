"""Tests for the single-toggle Origin 2027 App installer, OPXList.xml upsert, UX, and CLI."""

from __future__ import annotations

import ast
import base64
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from origin_mcp.bridge.installer import (
    APP_NAME,
    START_APP_NAME,
    STOP_APP_NAME,
    install_bridge_apps,
)
from origin_mcp.bridge.ux import TITLE_SUFFIX, BridgeStatusIndicator, append_bridge_log
from origin_mcp.cli import build_parser
from origin_mcp.cli import main as cli_main
from origin_mcp.protocol import ErrorCode, OriginMCPError
from origin_mcp.wsl_path import read_png_dimensions


def test_install_single_toggle_app_opxlist_bom_handshake_and_legacy_cleanup(
    tmp_path: Path,
) -> None:
    """Verify single-toggle App install, 64x64 RGBA icon, .ico, OPXList.xml, and legacy cleanup."""
    apps_dir = tmp_path / "Apps"
    res = install_bridge_apps(
        apps_dir,
        port=47699,
        handshake_path="/mnt/c/Users/crack/AppData/Local/Temp/custom_bridge.json",
    )

    assert res.app_dir == apps_dir / APP_NAME
    assert res.opx_list_path == apps_dir / "OPXList.xml"
    assert res.opx_list_path.is_file()
    assert res.removed_paths == []

    # Explicit UTF-16LE BOM + ShowApp=1 in package.ini
    raw_ini = (res.app_dir / "package.ini").read_bytes()
    assert raw_ini.startswith(b"\xff\xfe")
    ini_text = raw_ini[2:].decode("utf-16-le")
    assert f"Name={APP_NAME}" in ini_text
    assert "LaunchScript=Launch.ogs" in ini_text
    assert "ShowApp=1" in ini_text
    assert "Always=1" in ini_text

    # Toggle script has ZERO print() calls in AST (prevents ugly Script Window popup)
    import ast

    toggle_py = (res.app_dir / "toggle_bridge.py").read_text(encoding="utf-8")
    assert "47699" in toggle_py
    assert r"C:\\Users\\crack\\AppData\\Local\\Temp\\custom_bridge.json" in toggle_py
    assert "/mnt/c/" not in toggle_py
    parsed_ast = ast.parse(toggle_py)
    print_calls = [
        node
        for node in ast.walk(parsed_ast)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "print"
    ]
    assert print_calls == []
    assert "show_message_box(" in toggle_py
    assert "append_bridge_log(" in toggle_py

    # 64x64 RGBA PNG icon + valid ICO tray icon
    icon_path = res.app_dir / "AppIcon.png"
    assert read_png_dimensions(icon_path) == (64, 64)
    raw_icon = icon_path.read_bytes()
    assert raw_icon[24] == 8  # bit depth = 8
    assert raw_icon[25] == 6  # color type = 6 (RGBA)
    ico_bytes = (res.app_dir / "tray_connected.ico").read_bytes()
    assert ico_bytes[:4] == b"\x00\x00\x01\x00"

    # OPXList.xml uses pure CRLF newlines and registers ONLY the single toggle App
    raw_opx_bytes = res.opx_list_path.read_bytes()
    assert b"\r\n" in raw_opx_bytes
    assert b"\n" not in raw_opx_bytes.replace(b"\r\n", b"")

    tree = ET.parse(res.opx_list_path)
    pkgs = {p.attrib["Label"]: p for p in tree.getroot().findall("Package")}
    assert set(pkgs) == {APP_NAME}
    app_el = pkgs[APP_NAME].find("App")
    assert app_el is not None
    assert app_el.findtext("LaunchScript") == "Launch.ogs"
    assert app_el.findtext("Icon") == "AppIcon.png"
    assert app_el.findtext("AppFolder") == APP_NAME
    assert app_el.findtext("ShowApp") == "1"
    fn_blob = pkgs[APP_NAME].findtext("FileNameList") or ""
    decoded_blob = base64.b64decode(fn_blob)
    assert decoded_blob.endswith(b"\x00\x00")
    listed_files = decoded_blob[:-2].decode("utf-8").split("\x00")
    assert f"{APP_NAME}\\Launch.ogs" in listed_files
    assert f"{APP_NAME}\\toggle_bridge.py" in listed_files
    assert f"{APP_NAME}\\tray_connected.ico" in listed_files
    assert f"{APP_NAME}\\origin_mcp_bridge\\ux.py" in listed_files

    # Refuses to overwrite without replace=True
    with pytest.raises(OriginMCPError) as exc_info:
        install_bridge_apps(apps_dir, replace=False)
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR

    # Plant legacy Start & Stop folders, legacy .opx files, and OPXList entries + unrelated app
    root = tree.getroot()
    root.append(ET.Element("Package", {"Label": "Stats Advisor", "PkgID": "455"}))
    root.append(ET.Element("Package", {"Label": START_APP_NAME, "PkgID": "98701"}))
    root.append(ET.Element("Package", {"Label": STOP_APP_NAME, "PkgID": "98702"}))
    tree.write(res.opx_list_path, encoding="utf-8", xml_declaration=True)

    (apps_dir / START_APP_NAME).mkdir()
    (apps_dir / STOP_APP_NAME).mkdir()
    (apps_dir / f"{START_APP_NAME}.opx").write_bytes(b"old-opx")
    (apps_dir / f"{STOP_APP_NAME}.opx").write_bytes(b"old-opx")

    res2 = install_bridge_apps(apps_dir, replace=True, port=47631)
    assert not (apps_dir / START_APP_NAME).exists()
    assert not (apps_dir / STOP_APP_NAME).exists()
    assert not (apps_dir / f"{START_APP_NAME}.opx").exists()
    assert not (apps_dir / f"{STOP_APP_NAME}.opx").exists()
    assert len(res2.removed_paths) == 5

    tree2 = ET.parse(res2.opx_list_path)
    pkgs2 = {p.attrib["Label"]: p for p in tree2.getroot().findall("Package")}
    assert set(pkgs2) == {"Stats Advisor", APP_NAME}


def test_deployed_bridge_package_has_zero_third_party_dependencies(tmp_path: Path) -> None:
    """AST-verify that every deployed module inside origin_mcp_bridge uses ONLY Python stdlib."""
    apps_dir = tmp_path / "Apps"
    res = install_bridge_apps(apps_dir)
    pkg_dir = res.app_dir / "origin_mcp_bridge"
    stdlib_names = set(sys.stdlib_module_names) | {"origin_mcp_bridge", "originpro"}

    py_files = list(pkg_dir.glob("*.py"))
    assert len(py_files) == 6

    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in stdlib_names, f"Non-stdlib import {top!r} in {py_file.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                assert top in stdlib_names, f"Non-stdlib import {top!r} in {py_file.name}"


def test_status_indicator_updates_title_tray_and_restores_cleanly(tmp_path: Path) -> None:
    """Verify BridgeStatusIndicator sets/restores [MCP Bridge: ON] and adds/removes tray icon."""
    state: dict[str, Any] = {
        "title": "OriginPro 2027 - sample.opju",
        "tray_ops": [],
        "destroyed_icons": [],
    }

    class _Fn:
        def __init__(self, impl: Any) -> None:
            self._impl = impl
            self.argtypes: Any = None
            self.restype: Any = None

        def __call__(self, *args: Any) -> Any:
            assert self.argtypes is not None and self.restype is not None
            return self._impl(*args)

    def _get_text(_hwnd: Any, buf: Any, _n: int) -> int:
        buf.value = state["title"]
        return len(state["title"])

    def _set_text(_hwnd: Any, text: str) -> int:
        state["title"] = text
        return 1

    def _notify(msg: int, nid_ptr: Any) -> int:
        nid = nid_ptr._obj
        state["tray_ops"].append((msg, str(nid.szTip)))
        return 1

    class _User32:
        GetWindowTextW = _Fn(_get_text)
        SetWindowTextW = _Fn(_set_text)
        MessageBoxW = _Fn(lambda *_a: 1)
        LoadImageW = _Fn(lambda *_a: 0x12345678)
        LoadIconW = _Fn(lambda *_a: 0x1111)
        DestroyIcon = _Fn(lambda h: (state["destroyed_icons"].append(h), 1)[1])

    class _Shell32:
        Shell_NotifyIconW = _Fn(_notify)

    ico = tmp_path / "tray.ico"
    ico.write_bytes(b"fake-ico")

    ind = BridgeStatusIndicator(
        tray_ico_path=ico,
        user32=_User32(),
        shell32=_Shell32(),
        require_win32=False,
    )
    ind.activate(port=53519, main_hwnd=0x10001, tray_hwnd=0x10002)
    assert state["title"] == f"OriginPro 2027 - sample.opju{TITLE_SUFFIX}"
    assert state["tray_ops"] == [(0, "Origin MCP Bridge: Running (port 53519)")]

    # Simulate user saving project under new name while bridge is ON, then deactivating!
    state["title"] = f"OriginPro 2027 - renamed.opju{TITLE_SUFFIX}"
    ind.deactivate()
    assert state["title"] == "OriginPro 2027 - renamed.opju"
    assert state["tray_ops"][-1][0] == 2  # NIM_DELETE
    assert len(state["destroyed_icons"]) == 1

    log_file = tmp_path / "bridge.log"
    append_bridge_log("test entry", log_path=log_file)
    assert "test entry" in log_file.read_text(encoding="utf-8")


def test_cli_handshake_not_shadowed_by_subparsers_and_smoke(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """M5 regression: top-level `--handshake` before subcommand is preserved."""
    parser = build_parser()
    for subcmd in ("serve", "status", "doctor", "install-bridge"):
        parsed = parser.parse_args(["--handshake", "/tmp/custom.json", subcmd])
        assert parsed.handshake == "/tmp/custom.json"

    parsed_after = parser.parse_args(["status", "--handshake", "/tmp/after.json"])
    assert parsed_after.handshake == "/tmp/after.json"

    apps_dir = tmp_path / "CLIApps"
    rc = cli_main(["install-bridge", "--apps-dir", str(apps_dir), "--port", "47640"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["app_dir"] == str(apps_dir / APP_NAME)
    assert out["opx_list_path"] == str(apps_dir / "OPXList.xml")
    assert out["created_files_count"] >= 11

    rc_doc = cli_main(["--handshake", str(tmp_path / "missing_bridge.json"), "doctor"])
    assert rc_doc == 1
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["healthy"] is False
    assert doc_out["handshake_path"] == str(tmp_path / "missing_bridge.json")
    assert doc_out["error"]["code"] == "BRIDGE_UNREACHABLE"
