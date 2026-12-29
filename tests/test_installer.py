"""Tests for the clean-room Origin 2027 App installer, OPXList.xml upsert, and CLI options."""

from __future__ import annotations

import ast
import base64
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from origin_mcp.bridge.installer import START_APP_NAME, STOP_APP_NAME, install_bridge_apps
from origin_mcp.cli import build_parser
from origin_mcp.cli import main as cli_main
from origin_mcp.protocol import ErrorCode, OriginMCPError
from origin_mcp.wsl_path import read_png_dimensions


def test_install_bridge_apps_fresh_opxlist_bom_handshake_and_replace(tmp_path: Path) -> None:
    """C4 + L4: OPXList.xml creation/upsert, ShowApp=1, UTF-16LE BOM, Win handshake path."""
    apps_dir = tmp_path / "Apps"
    res = install_bridge_apps(
        apps_dir,
        port=47699,
        handshake_path="/mnt/c/Users/crack/AppData/Local/Temp/custom_bridge.json",
    )

    assert res.start_app_dir == apps_dir / START_APP_NAME
    assert res.stop_app_dir == apps_dir / STOP_APP_NAME
    assert res.opx_list_path == apps_dir / "OPXList.xml"
    assert res.opx_list_path.is_file()
    assert res.removed_paths == []

    # Explicit UTF-16LE BOM + ShowApp=1 in package.ini
    raw_ini = (res.start_app_dir / "package.ini").read_bytes()
    assert raw_ini.startswith(b"\xff\xfe")
    ini_text = raw_ini[2:].decode("utf-16-le")
    assert f"Name={START_APP_NAME}" in ini_text
    assert "LaunchScript=Launch.ogs" in ini_text
    assert "ShowApp=1" in ini_text
    assert "Always=1" in ini_text

    # WSL handshake path normalized to Windows drive path in both launch scripts!
    start_py = (res.start_app_dir / "start_bridge.py").read_text(encoding="utf-8")
    stop_py = (res.stop_app_dir / "stop_bridge.py").read_text(encoding="utf-8")
    assert "47699" in start_py
    assert r"C:\\Users\\crack\\AppData\\Local\\Temp\\custom_bridge.json" in start_py
    assert r"C:\\Users\\crack\\AppData\\Local\\Temp\\custom_bridge.json" in stop_py
    assert "/mnt/c/" not in start_py
    assert "/mnt/c/" not in stop_py

    # Verify 64x64 RGBA PNG icons (IHDR color type 6 = RGBA, transparent corners)
    for icon_path in (res.start_app_dir / "AppIcon.png", res.stop_app_dir / "AppIcon.png"):
        assert read_png_dimensions(icon_path) == (64, 64)
        raw_icon = icon_path.read_bytes()
        assert raw_icon[24] == 8  # bit depth = 8
        assert raw_icon[25] == 6  # color type = 6 (RGBA)

    # Verify OPXList.xml uses pure CRLF newlines (N5c), schema, and double-null base64 FileNameList
    raw_opx_bytes = res.opx_list_path.read_bytes()
    assert b"\r\n" in raw_opx_bytes
    assert b"\n" not in raw_opx_bytes.replace(b"\r\n", b"")

    tree = ET.parse(res.opx_list_path)
    pkgs = {p.attrib["Label"]: p for p in tree.getroot().findall("Package")}
    assert set(pkgs) == {START_APP_NAME, STOP_APP_NAME}
    start_app = pkgs[START_APP_NAME].find("App")
    assert start_app is not None
    assert start_app.findtext("LaunchScript") == "Launch.ogs"
    assert start_app.findtext("Icon") == "AppIcon.png"
    assert start_app.findtext("AppFolder") == START_APP_NAME
    assert start_app.findtext("ShowApp") == "1"
    fn_blob = pkgs[START_APP_NAME].findtext("FileNameList") or ""
    decoded_blob = base64.b64decode(fn_blob)
    assert decoded_blob.endswith(b"\x00\x00")
    listed_files = decoded_blob[:-2].decode("utf-8").split("\x00")
    assert f"{START_APP_NAME}\\Launch.ogs" in listed_files
    assert f"{START_APP_NAME}\\origin_mcp_bridge\\server.py" in listed_files

    # Refuses to overwrite without replace=True
    with pytest.raises(OriginMCPError) as exc_info:
        install_bridge_apps(apps_dir, replace=False)
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR

    # Inject unrelated built-in app + stale third-party LaunchScript into OPXList.xml,
    # plus legacy .opx files, then verify --replace preserves unrelated app & replaces ours!
    root = tree.getroot()
    unrelated = ET.Element("Package", {"Label": "Stats Advisor", "PkgID": "455"})
    root.append(unrelated)
    stale_ls = start_app.find("LaunchScript")
    assert stale_ls is not None
    stale_ls.text = "stale_third_party.vbs"
    tree.write(res.opx_list_path, encoding="utf-8", xml_declaration=True)

    legacy_start_opx = apps_dir / f"{START_APP_NAME}.opx"
    legacy_stop_opx = apps_dir / f"{STOP_APP_NAME}.opx"
    stale_file = res.start_app_dir / "stale_third_party.py"
    legacy_start_opx.write_bytes(b"old-opx")
    legacy_stop_opx.write_bytes(b"old-opx")
    stale_file.write_text("# legacy", encoding="utf-8")

    res2 = install_bridge_apps(apps_dir, replace=True, port=47631)
    assert not legacy_start_opx.exists()
    assert not legacy_stop_opx.exists()
    assert not stale_file.exists()
    assert len(res2.removed_paths) == 4

    tree2 = ET.parse(res2.opx_list_path)
    pkgs2 = {p.attrib["Label"]: p for p in tree2.getroot().findall("Package")}
    assert "Stats Advisor" in pkgs2
    assert pkgs2[START_APP_NAME].findtext("App/LaunchScript") == "Launch.ogs"


def test_deployed_bridge_package_has_zero_third_party_dependencies(tmp_path: Path) -> None:
    """AST-verify that every deployed module inside origin_mcp_bridge uses ONLY Python stdlib."""
    apps_dir = tmp_path / "Apps"
    res = install_bridge_apps(apps_dir)
    pkg_dir = res.start_app_dir / "origin_mcp_bridge"
    stdlib_names = set(sys.stdlib_module_names) | {"origin_mcp_bridge", "originpro"}

    py_files = list(pkg_dir.glob("*.py"))
    assert len(py_files) == 5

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
    assert out["opx_list_path"] == str(apps_dir / "OPXList.xml")
    assert out["created_files_count"] >= 11

    rc_doc = cli_main(["--handshake", str(tmp_path / "missing_bridge.json"), "doctor"])
    assert rc_doc == 1
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["healthy"] is False
    assert doc_out["handshake_path"] == str(tmp_path / "missing_bridge.json")
    assert doc_out["error"]["code"] == "BRIDGE_UNREACHABLE"
