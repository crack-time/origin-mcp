"""Tests for the single-toggle Origin 2027 App installer and stdlib-only bridge package."""

from __future__ import annotations

import ast
import base64
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from origin_mcp.bridge.installer import (
    APP_NAME,
    START_APP_NAME,
    STOP_APP_NAME,
    install_bridge_apps,
)
from origin_mcp.paths import read_png_dimensions
from origin_mcp.protocol import ErrorCode, OriginMCPError


def test_install_single_toggle_app_opxlist_bom_handshake_and_legacy_cleanup(
    tmp_path: Path,
) -> None:
    """Verify single-toggle App install, UTF-16LE BOM, OPXList.xml, and legacy cleanup."""
    apps_dir = tmp_path / "Apps"
    res = install_bridge_apps(
        apps_dir,
        port=47699,
        handshake_path="/mnt/c/Users/alice/AppData/Local/Temp/custom_bridge.json",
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

    # Toggle script has ZERO print() calls in AST and uses module-level imports (H1)
    toggle_py = (res.app_dir / "toggle_bridge.py").read_text(encoding="utf-8")
    assert "47699" in toggle_py
    assert r"C:\\Users\\alice\\AppData\\Local\\Temp\\custom_bridge.json" in toggle_py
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
    assert not any(
        isinstance(node, ast.ImportFrom) and (node.module or "").startswith("origin_mcp_bridge.")
        for node in ast.walk(parsed_ast)
    )
    assert "show_message_box(" in toggle_py
    assert "append_bridge_log(" in toggle_py
    assert not (res.app_dir / "tray_connected.ico").exists()

    # 64x64 PNG icon
    assert read_png_dimensions(res.app_dir / "AppIcon.png") == (64, 64)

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
    assert app_el.findtext("ShowApp") == "1"
    fn_blob = pkgs[APP_NAME].findtext("FileNameList") or ""
    decoded_blob = base64.b64decode(fn_blob)
    assert decoded_blob.endswith(b"\x00\x00")
    listed_files = decoded_blob[:-2].decode("utf-8").split("\x00")
    assert f"{APP_NAME}\\Launch.ogs" in listed_files
    assert f"{APP_NAME}\\toggle_bridge.py" in listed_files
    assert f"{APP_NAME}\\tray_connected.ico" not in listed_files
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
