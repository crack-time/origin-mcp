"""Tests for the clean-room Origin 2027 App installer and CLI commands."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from origin_mcp.bridge.installer import START_APP_NAME, STOP_APP_NAME, install_bridge_apps
from origin_mcp.cli import main as cli_main
from origin_mcp.protocol import ErrorCode, OriginMCPError
from origin_mcp.wsl_path import read_png_dimensions


def test_install_bridge_apps_fresh_refusal_and_replace_cleanup(tmp_path: Path) -> None:
    apps_dir = tmp_path / "Apps"
    res = install_bridge_apps(apps_dir, port=47699)

    assert res.start_app_dir == apps_dir / START_APP_NAME
    assert res.stop_app_dir == apps_dir / STOP_APP_NAME
    assert res.removed_paths == []

    # Verify Start App artifacts
    assert (res.start_app_dir / "package.ini").is_file()
    ini_text = (res.start_app_dir / "package.ini").read_bytes().decode("utf-16")
    assert f"Name={START_APP_NAME}" in ini_text
    assert "LaunchScript=Launch.ogs" in ini_text
    assert "Always=1" in ini_text
    assert (res.start_app_dir / "Launch.ogs").is_file()
    assert read_png_dimensions(res.start_app_dir / "AppIcon.png") == (32, 32)
    assert "47699" in (res.start_app_dir / "start_bridge.py").read_text(encoding="utf-8")

    # Verify Stop App artifacts
    assert (res.stop_app_dir / "package.ini").is_file()
    assert (res.stop_app_dir / "Launch.ogs").is_file()
    assert read_png_dimensions(res.stop_app_dir / "AppIcon.png") == (32, 32)
    assert (res.stop_app_dir / "stop_bridge.py").is_file()

    # Refuses to overwrite without replace=True
    with pytest.raises(OriginMCPError) as exc_info:
        install_bridge_apps(apps_dir, replace=False)
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR

    # Plant legacy .opx files and stale file inside old folder, then test replace=True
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


def test_cli_install_bridge_and_doctor_smoke(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    apps_dir = tmp_path / "CLIApps"
    rc = cli_main(["install-bridge", "--apps-dir", str(apps_dir), "--port", "47640"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["created_files_count"] >= 10

    # Doctor against a missing handshake returns exit code 1 with structured JSON diagnostics.
    rc_doc = cli_main(["doctor", "--handshake", str(tmp_path / "missing_bridge.json")])
    assert rc_doc == 1
    doc_out = json.loads(capsys.readouterr().out)
    assert doc_out["healthy"] is False
    assert doc_out["error"]["code"] == "BRIDGE_UNREACHABLE"
