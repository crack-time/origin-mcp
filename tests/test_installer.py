"""Tests for the automatic Origin Bridge installer and stdlib-only runtime."""

from __future__ import annotations

import ast
import base64
import codecs
import contextlib
import ctypes
import json
import os
import runpy
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from origin_mcp import __version__
from origin_mcp import paths as paths_mod
from origin_mcp.bridge.autostart import EVENT_FILE, EVENT_NAME
from origin_mcp.bridge.installation import BINDING_FILE, LOCK_FILE, Installation, installation_lock
from origin_mcp.bridge.installer import (
    APP_NAME,
    BRIDGE_MANIFEST,
    START_APP_NAME,
    STOP_APP_NAME,
    install_bridge_apps,
    revoke_bridge_autostart,
)
from origin_mcp.bridge.wire import BRIDGE_VERSION, PROTOCOL_VERSION
from origin_mcp.cli import main as cli_main
from origin_mcp.protocol import ErrorCode, OriginMCPError


def _legacy_package(label: str, pkg_id: int) -> ET.Element:
    package = ET.Element("Package", {"Label": label, "PkgID": str(pkg_id)})
    ET.SubElement(ET.SubElement(package, "Package"), "Author").text = "origin-mcp"
    return package


def test_install_automatic_runtime_without_gallery_and_legacy_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps_dir = tmp_path / "Apps"
    res = install_bridge_apps(apps_dir, port=47699)
    assert res.app_dir == apps_dir / APP_NAME
    opx = apps_dir / "OPXList.xml"
    assert res.opx_list_path is None
    assert not opx.exists()  # no new Gallery registry on fresh install
    assert res.removed_paths == []
    raw_ini = (res.app_dir / BRIDGE_MANIFEST).read_bytes()
    assert raw_ini.startswith(codecs.BOM_UTF16_LE)
    ini_text = raw_ini.decode("utf-16")
    assert f"Name={APP_NAME}" in ini_text and f"Version={BRIDGE_VERSION}" in ini_text
    assert BRIDGE_VERSION == __version__ == "0.7.0"
    deployed_wire = runpy.run_path(str(res.app_dir / "origin_mcp_bridge" / "wire.py"))
    assert deployed_wire["BRIDGE_VERSION"] == BRIDGE_VERSION
    assert deployed_wire["PROTOCOL_VERSION"] == PROTOCOL_VERSION
    startup_script = (res.app_dir / "autostart_bridge.py").read_text(encoding="utf-8")
    assert "47699" in startup_script
    assert not any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print"
        for node in ast.walk(ast.parse(startup_script))
    )
    for name in ("package.ini", "AppIcon.png", "Launch.ogs", "toggle_bridge.py"):
        assert not (res.app_dir / name).exists()

    with pytest.raises(OriginMCPError, match="fixed handshake"):
        install_bridge_apps(apps_dir, handshake_path="/mnt/c/users/alice/bridge.json")
    with pytest.raises(OriginMCPError) as exc_info:
        install_bridge_apps(apps_dir, replace=False)
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR

    # A failed payload write must leave the running release's files available.
    import origin_mcp.bridge.installer as installer_mod

    real_write = installer_mod._write_synced

    def fail_staged_write(path: Path, data: bytes) -> None:
        if path.name == "runtime.py":
            raise OSError("fixture staging error")
        real_write(path, data)

    with monkeypatch.context() as staging:
        staging.setattr(installer_mod, "_write_synced", fail_staged_write)
        with pytest.raises(OriginMCPError, match="fixture staging error"):
            install_bridge_apps(apps_dir, replace=True)
    assert (res.app_dir / "autostart_bridge.py").read_text(encoding="utf-8") == startup_script
    assert (res.app_dir / "origin_mcp_bridge" / "runtime.py").is_file()
    assert not list(apps_dir.glob(".origin-mcp-refresh-*"))

    root = ET.Element("OriginStorage")
    root.append(ET.Element("Package", {"Label": "Stats Advisor", "PkgID": "455"}))
    for label, pid in ((APP_NAME, 98700), (START_APP_NAME, 98701), (STOP_APP_NAME, 98702)):
        package = _legacy_package(label, pid)
        if label != APP_NAME:
            entries = [f"{label}.opx"]
            if label == START_APP_NAME:
                entries.append(f"{label}/origin_mcp_bridge/server.py")
            ET.SubElement(package, "FileNameList").text = base64.b64encode(
                ("\0".join(entries) + "\0\0").encode()
            ).decode()
        root.append(package)
    ET.ElementTree(root).write(opx, encoding="utf-8", xml_declaration=True)
    for name in ("package.ini", "AppIcon.png", "Launch.ogs", "toggle_bridge.py"):
        (res.app_dir / name).write_text("legacy")
    for name in (START_APP_NAME, STOP_APP_NAME):
        (apps_dir / name).mkdir()
        (apps_dir / f"{name}.opx").write_bytes(b"old-opx")
    start_pkg = apps_dir / START_APP_NAME / "origin_mcp_bridge"
    start_pkg.mkdir()
    (start_pkg / "server.py").write_text("# legacy module")
    (apps_dir / START_APP_NAME / "notes.txt").write_text("user notes")
    # The registry remains as ownership evidence if publication stops.
    # A concurrent unrelated package must survive the explicit retry.
    real_replace = os.replace

    def fail_registry_replace(src: Path, dst: Path) -> None:
        if Path(dst) == opx:
            newer = ET.parse(opx)
            newer.getroot().append(ET.Element("Package", {"Label": "Concurrent", "PkgID": "456"}))
            newer.write(opx, encoding="utf-8")
            raise PermissionError("Windows sharing conflict")
        real_replace(src, dst)

    with monkeypatch.context() as locked:
        locked.setattr(os, "replace", fail_registry_replace)
        with pytest.raises(OriginMCPError, match="sharing conflict"):
            install_bridge_apps(apps_dir, replace=True, port=47631)
    assert (res.app_dir / "toggle_bridge.py").exists()
    assert "Concurrent" in opx.read_text()
    res2 = install_bridge_apps(apps_dir, replace=True, port=47631)
    assert res2.opx_list_path == opx
    assert len(res2.removed_paths) == 0  # The first attempt already retired inventoried files.
    assert not (apps_dir / STOP_APP_NAME).exists()
    assert not (apps_dir / f"{START_APP_NAME}.opx").exists()
    assert not (apps_dir / f"{STOP_APP_NAME}.opx").exists()
    assert not start_pkg.exists()
    assert (apps_dir / START_APP_NAME / "notes.txt").read_text() == "user notes"
    for name in ("package.ini", "AppIcon.png", "Launch.ogs", "toggle_bridge.py"):
        assert (res2.app_dir / name).read_text() == "legacy"  # Not owned by the modern App.
    after = ET.parse(opx)
    assert [p.attrib["Label"] for p in after.getroot().findall("Package")] == [
        "Stats Advisor",
        "Concurrent",
    ]
    # A foreign package with a colliding label must never be removed.
    foreign = ET.SubElement(after.getroot(), "Package", {"Label": APP_NAME, "PkgID": "44"})
    foreign.set("Other", "keep")
    after.write(opx, encoding="utf-8")
    original = opx.read_bytes()
    with pytest.raises(OriginMCPError, match="Cannot verify ownership"):
        install_bridge_apps(apps_dir, replace=True)
    assert opx.read_bytes() == original
    assert (res2.app_dir / BRIDGE_MANIFEST).exists()


@pytest.mark.parametrize(
    ("encoding", "bom"),
    [("utf-8", b""), ("utf-16-le", codecs.BOM_UTF16_LE), ("utf-16-be", codecs.BOM_UTF16_BE)],
)
def test_gallery_cleanup_preserves_document_metadata(
    tmp_path: Path, encoding: str, bom: bytes
) -> None:
    apps = tmp_path / "Apps"
    apps.mkdir()
    opx = apps / "OPXList.xml"
    declared = "UTF-8" if encoding == "utf-8" else "UTF-16"
    header = (
        f'<?xml version="1.0" encoding="{declared}" standalone="yes"?>\r\n'
        "<!-- 外部注释 before -->\r\n<?origin-before preserve-me?>\r\n"
        '<!DOCTYPE OriginStorage [<!ENTITY user "unrelated">]>\r\n'
        '<OriginStorage xmlns:dt="urn:schemas-microsoft-com:datatypes" Version="7">\r\n'
    )
    owned = (
        f'<Package Label="{APP_NAME}" PkgID="98700">'
        "<Package><Author>origin-mcp</Author></Package></Package>"
    )
    other = (
        "\r\n<!-- inner comment --><?inner metadata?>\r\n"
        '<Package Label="Foreign" PkgID="300" dt:dt="bin.base64">'
        "<Data>&user;</Data></Package>\r\n"
        '<Metadata Value="keep this" />\r\n'
    )
    legacy = (
        f'<Package Label="{START_APP_NAME}" PkgID="98701">'
        "<Package><Author>origin-mcp</Author></Package></Package >"
    )
    trailer = "\r\n</OriginStorage>\r\n<?origin-after keep?>\r\n<!-- after -->\r\n"
    original = header + owned + other + legacy + trailer
    opx.write_bytes(bom + original.encode(encoding))
    res = install_bridge_apps(apps, replace=True)
    assert res.opx_list_path == opx
    assert opx.read_bytes() == bom + (header + other + trailer).encode(encoding)
    assert [p.get("Label") for p in ET.parse(opx).getroot().findall("Package")] == ["Foreign"]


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


@pytest.mark.parametrize("encoding,bom", [("utf-16-le", codecs.BOM_UTF16_LE), ("utf-8", b"")])
def test_auto_start_profile_registration_preserves_unrelated_settings(
    tmp_path: Path, encoding: str, bom: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps = tmp_path / "科研 Apps"
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: apps)
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    uff = tmp_path / "User Files"
    uff.mkdir()
    ini = uff / "Origin.ini"
    event = uff / EVENT_FILE
    existing = uff / "OEvents.ogs"
    existing.write_bytes(b"// user-owned events")
    original = (
        "[Config]\\r\\n; Ogs1 = OEvents\\r\\nOgs1 = UserEvents\\r\\n"
        "Ogs3 = AnotherHandler\\r\\n; keep comments\\r\\n[Other]\\r\\nLabel=中文\\r\\n"
    ).replace("\\r\\n", "\r\n")
    original_bytes = bom + original.encode(encoding)
    ini.write_bytes(original_bytes)
    initial = install_bridge_apps(apps)
    assert initial.auto_start is None
    assert not event.exists() and ini.read_bytes() == original_bytes
    assert (initial.app_dir / "autostart_bridge.py").is_file()
    enabled = install_bridge_apps(apps, replace=True, auto_start=True, origin_user_files=uff)
    assert enabled.auto_start is True and enabled.startup_event_path == event
    updated = ini.read_bytes()
    expected = original.replace("[Config]\r\n", f"[Config]\r\nOgs2 = {EVENT_NAME}\r\n")
    assert updated == bom + expected.encode(encoding)
    hook = event.read_text(encoding="ascii")
    assert "[AfterCompileSystem]" in hook and "%1 == 1" in hook
    assert 'queue -p "run.section(%YOriginMCPBridgeAutoStart.ogs,StartBridge);";' in hook
    assert "autostart_bridge.py" in hook and "__omcp_start.IsFile()" in hook
    assert "[OnExitOrigin]" not in hook  # use existing owner-close teardown
    install_bridge_apps(apps, replace=True, auto_start=True, origin_user_files=uff)
    assert ini.read_bytes() == updated
    install_bridge_apps(apps, replace=True)  # routine updates must retain the explicit opt-in
    assert ini.read_bytes() == updated and event.exists()
    event_path, retained = revoke_bridge_autostart(uff)
    assert event_path == event and retained is False
    assert not event.exists() and ini.read_bytes() == original_bytes
    assert existing.read_bytes() == b"// user-owned events"


def test_auto_start_refuses_unverified_profile_and_unowned_event(tmp_path: Path) -> None:
    apps = tmp_path / "Apps"
    uff = tmp_path / "User Files"
    uff.mkdir()
    with pytest.raises(OriginMCPError, match="User Files Folder"):
        install_bridge_apps(apps, auto_start=True)
    with pytest.raises(OriginMCPError, match=r"Origin\.ini was not found"):
        install_bridge_apps(apps, auto_start=True, origin_user_files=uff)
    assert not apps.exists()
    ini = uff / "Origin.ini"
    ini.write_bytes(b"[Config]\r\nOgs1=UserEvent\r\n")
    event = uff / EVENT_FILE
    event.write_bytes(b"// not ours")
    with pytest.raises(OriginMCPError, match="not the managed"):
        install_bridge_apps(apps, auto_start=True, origin_user_files=uff)
    # An unknown file never blocks revocation of our named registration.
    ini.write_bytes(b"[Config]\r\nOgs1=UserEvent\r\nOgs2=OriginMCPBridgeAutoStart\r\n")
    event_path, retained = revoke_bridge_autostart(uff)
    assert event_path == event and retained is True
    assert event.read_bytes() == b"// not ours"
    assert ini.read_bytes() == b"[Config]\r\nOgs1=UserEvent\r\n"
    assert not apps.exists()


def test_cli_auto_start_and_uninstall_recovers_from_broken_opx(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    apps = tmp_path / "Apps"
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: apps)
    monkeypatch.setattr("origin_mcp.cli.origin_profile_apps_dir", lambda: apps)
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    uff = tmp_path / "User Files"
    uff.mkdir()
    ini = uff / "Origin.ini"
    ini.write_text("[Config]\nOgs1=Existing\n", encoding="utf-8")
    base = ["install-bridge", "--apps-dir", str(tmp_path / "Apps"), "--replace"]
    assert cli_main(["setup", "--origin-user-files", str(uff)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["auto_start"] is True
    assert payload["opx_list_path"] is None
    assert payload["mcp_version"] == payload["bridge_version"] == "0.7.0"
    assert payload["activation"] == "next_origin_launch"
    assert payload["origin_user_files"] == str(uff)
    assert Path(payload["startup_event_path"]) == uff / EVENT_FILE
    # Migration from the released manifest, which kept the port in the launcher.
    app = apps / APP_NAME
    launcher = app / "autostart_bridge.py"
    launcher.write_text(launcher.read_text().replace('"47631"', '"48567"'), encoding="utf-8")
    manifest = app / BRIDGE_MANIFEST
    manifest.write_bytes(
        manifest.read_text(encoding="utf-16").split("[Bridge]")[0].encode("utf-16")
    )
    extra = app / "user-calibration.ini"
    extra.write_bytes(b"user calibration")
    user_launch = app / "Launch.ogs"
    user_launch.write_bytes(b"user-owned Launch.ogs")
    untouched = apps / ".origin-mcp-refresh-unowned"
    untouched.mkdir()
    (untouched / "notes").write_text("unrelated")
    registered_ini = ini.read_bytes()
    previous_launcher = launcher.read_bytes()
    previous_manifest = manifest.read_bytes()
    # Force a new generation while retaining the complete previous package.
    (app / "origin_mcp_bridge" / "runtime.py").write_bytes(
        (app / "origin_mcp_bridge" / "runtime.py").read_bytes() + b"\n# previous release\n"
    )
    real_replace = os.replace
    repair = ["setup", "--origin-user-files", str(uff)]

    def probe_startup() -> dict[str, Any]:
        # Run autostart_bridge.py in a fresh interpreter (no repo src on sys.path)
        # to confirm Origin finds a complete, importable package after each interrupt.
        code = (
            "import json, pathlib, runpy, sys\n"
            "app = pathlib.Path(sys.argv[1])\n"
            "ns = runpy.run_path(str(app / 'autostart_bridge.py'), run_name='probe')\n"
            "import origin_mcp_bridge.runtime as rt\n"
            "import origin_mcp_bridge.server as srv\n"
            "import origin_mcp_bridge.ux as ux\n"
            "import origin_mcp_bridge.wire as wire\n"
            "probe = {}\n"
            "def start_bridge(*, port, handshake_path, automatic):\n"
            "    probe.update(port=port, automatic=automatic, "
            "runtime=str(pathlib.Path(rt.__file__)), "
            "server=str(pathlib.Path(srv.__file__)), "
            "legacy='previous release' in pathlib.Path(rt.__file__).read_text())\n"
            "    return {'port': port}\n"
            "srv.start_bridge = start_bridge\n"
            "ns['main']()\n"
            "print(json.dumps(probe))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code, str(app)],
            capture_output=True,
            text=True,
            check=True,
            env={
                "ORIGIN_MCP_TEMP_DIR": str(tmp_path / "Temp"),
                "PATH": os.environ.get("PATH", ""),
            },
        )
        result: dict[str, Any] = json.loads(proc.stdout)
        return result

    for stop_at, expect_legacy in (
        ("payload", True),
        ("launcher", True),
        ("manifest", False),
    ):

        def interrupt_publish(src: Path, dst: Path, _stop: str = stop_at) -> None:
            dst_path = Path(dst)
            if _stop == "payload" and dst_path.name.startswith(".origin-mcp-payload-"):
                raise SystemExit(78)
            if _stop == "launcher" and dst_path == launcher:
                assert any(app.glob(".origin-mcp-payload-*"))
                raise SystemExit(78)
            if _stop == "manifest" and dst_path == manifest:
                raise SystemExit(78)
            real_replace(src, dst)

        with monkeypatch.context() as interrupted:
            interrupted.setattr(os, "replace", interrupt_publish)
            with pytest.raises(SystemExit) as exited:
                cli_main(repair)
            assert exited.value.code == 78
        if stop_at != "manifest":
            assert launcher.read_bytes() == previous_launcher
            assert manifest.read_bytes() == previous_manifest
        else:
            assert manifest.read_bytes() == previous_manifest
        assert ini.read_bytes() == registered_ini
        assert (uff / EVENT_FILE).exists()
        started = probe_startup()
        assert started["port"] == 48567
        assert started["legacy"] is expect_legacy
    assert cli_main(repair) == 0
    capsys.readouterr()
    assert probe_startup()["legacy"] is False
    assert extra.read_bytes() == b"user calibration"
    assert user_launch.read_bytes() == b"user-owned Launch.ogs"
    assert "Port=48567" in manifest.read_text(encoding="utf-16")
    assert 'ORIGIN_MCP_BRIDGE_PORT", "48567"' in launcher.read_text()
    assert ini.read_bytes() == registered_ini
    assert list(apps.glob(".origin-mcp-refresh-*")) == [untouched]
    extra.unlink()  # Verify modern App Launch.ogs is retained by uninstall-bridge too.
    assert cli_main(base) == 0
    assert json.loads(capsys.readouterr().out)["auto_start"] is None
    assert (uff / EVENT_FILE).exists()
    assert user_launch.read_bytes() == b"user-owned Launch.ogs"
    # The safe INI revocation is independent of the Gallery registry. A partial
    # uninstall reports failure and keeps the CLI available for retry.
    opx = apps / "OPXList.xml"
    saved_opx = b"<OriginStorage/>"
    opx.write_bytes(b"not xml")
    cmd = ["uninstall-bridge", "--apps-dir", str(apps), "--origin-user-files", str(uff)]
    assert cli_main(cmd) == 1
    revoked = json.loads(capsys.readouterr().err)
    assert revoked["failed_step"] == "app_registration"
    assert revoked["steps"]["startup_registration"] == "complete"
    assert revoked["steps"]["startup_handler"] == "complete"
    assert revoked["steps"]["bridge_files"] == "pending"
    assert revoked["client_config"] == revoked["mcp_package"] == "pending"
    assert opx.read_bytes() == b"not xml"
    assert ini.read_text(encoding="utf-8") == "[Config]\nOgs1=Existing\n"
    assert not (uff / EVENT_FILE).exists()
    assert (apps / APP_NAME).exists()

    # Repair the registry and retry. Unrelated Gallery registration and files
    # remain; modern App Launch.ogs must stop uninstall until removed by the user.
    opx.write_bytes(saved_opx)
    assert cli_main(cmd) == 1
    assert json.loads(capsys.readouterr().err)["failed_step"] == "bridge_files"
    assert user_launch.read_bytes() == b"user-owned Launch.ogs"
    user_launch.unlink()
    tree = ET.parse(opx)
    tree.getroot().append(ET.Element("Package", {"Label": "OtherApp", "PkgID": "455"}))
    tree.write(opx, encoding="utf-8")
    other = apps / "OtherApp"
    other.mkdir()
    (other / "data.txt").write_text("preserve")
    assert cli_main(cmd) == 0
    removed = json.loads(capsys.readouterr().out)
    assert removed["ok"] and all(v == "complete" for v in removed["steps"].values())
    assert not (apps / APP_NAME).exists()
    assert (other / "data.txt").read_text() == "preserve"
    assert [p.attrib["Label"] for p in ET.parse(opx).getroot().findall("Package")] == ["OtherApp"]
    assert cli_main(cmd) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    with pytest.raises(SystemExit) as rejected:
        cli_main(["install-bridge", "--no-auto-start"])
    assert rejected.value.code == 2


def test_auto_start_apps_mismatch_legacy_pins_and_invalid_port_are_preflight_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    correct = tmp_path / "科研 用户" / "OriginLab" / "Apps"
    wrong = tmp_path / "Other Apps"
    uff = tmp_path / "Origin User Files"
    uff.mkdir()
    ini = uff / "Origin.ini"
    original = b"[Config]\r\nOgs1=UserEvent\r\n"
    ini.write_bytes(original)
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: correct)
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    base = ["install-bridge", "--auto-start", "--origin-user-files", str(uff)]
    assert cli_main([*base, "--apps-dir", str(wrong)]) == 1
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["details"]["origin_apps_dir"] == str(correct)
    assert err["details"]["requested_apps_dir"] == str(wrong)
    monkeypatch.setenv("ORIGIN_MCP_APPS_DIR", str(wrong))
    assert cli_main(base) == 1
    assert "actual Apps directory" in json.loads(capsys.readouterr().err)["error"]["message"]
    # Even an explicit correct argument must not silently mask a conflicting environment.
    assert cli_main([*base, "--apps-dir", str(correct)]) == 1
    assert "actual Apps directory" in json.loads(capsys.readouterr().err)["error"]["message"]
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR")
    assert cli_main([*base, "--apps-dir", str(correct), "--port", "65536"]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["details"]["port"] == 65536
    assert cli_main([*base, "--apps-dir", str(correct), "--handshake", str(tmp_path / "old")]) == 1
    assert "fixed handshake" in json.loads(capsys.readouterr().err)["error"]["message"]
    monkeypatch.setenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", str(tmp_path / "old"))
    assert cli_main([*base, "--apps-dir", str(correct)]) == 1
    assert "ORIGIN_MCP_BRIDGE_HANDSHAKE" in json.loads(capsys.readouterr().err)["error"]["hint"]
    assert not wrong.exists() and not correct.exists() and not (uff / EVENT_FILE).exists()
    assert ini.read_bytes() == original


@pytest.mark.parametrize("lock_kind", ["read", "unlink"])
def test_revoke_keeps_locked_managed_script_but_removes_registration(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    lock_kind: str,
) -> None:
    apps = tmp_path / "Apps"
    uff = tmp_path / "User Files"
    uff.mkdir()
    ini = uff / "Origin.ini"
    original_ini = b"[Config]\r\nOgs1=UserEvent\r\nOgs4=OtherEvent\r\n"
    ini.write_bytes(original_ini)
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: apps)
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    install_bridge_apps(apps, auto_start=True, origin_user_files=uff)
    event = uff / EVENT_FILE
    original_event = event.read_bytes()
    original_unlink = Path.unlink
    original_read = Path.read_bytes

    def locked_read(path: Path) -> bytes:
        if path == event:
            # Simulate Windows CreateFile with no FILE_SHARE_READ.
            raise PermissionError("sharing violation: read")
        return original_read(path)

    def locked_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == event:
            raise PermissionError("sharing violation: delete")
        original_unlink(path, *args, **kwargs)

    with contextlib.ExitStack() as stack:
        lock = stack.enter_context(monkeypatch.context())
        if lock_kind == "read" and sys.platform == "win32":
            # Native Win32 regression: a real handle with share mode zero denies
            # all subsequent reads/deletes until after the opt-out command.
            win_dll = getattr(ctypes, "WinDLL", None)
            assert win_dll is not None
            kernel32 = win_dll("kernel32", use_last_error=True)
            create = kernel32.CreateFileW
            create.argtypes = [
                ctypes.c_wchar_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.c_uint32,
                ctypes.c_void_p,
            ]
            create.restype = ctypes.c_void_p
            close = kernel32.CloseHandle
            close.argtypes = [ctypes.c_void_p]
            close.restype = ctypes.c_int
            handle = create(str(event), 0x80000000, 0, None, 3, 0x80, None)
            assert handle not in (None, ctypes.c_void_p(-1).value)
            stack.callback(close, handle)
            with pytest.raises(PermissionError):
                event.read_bytes()
        else:
            if lock_kind == "read":
                lock.setattr(Path, "read_bytes", locked_read)
            lock.setattr(Path, "unlink", locked_unlink)
        cmd = ["uninstall-bridge", "--apps-dir", str(apps), "--origin-user-files", str(uff)]
        assert cli_main(cmd) == 1
        revoked = json.loads(capsys.readouterr().err)
        assert revoked["steps"]["startup_registration"] == "complete"
        assert revoked["failed_step"] == "startup_handler"
        assert revoked["startup_event_retained"] is True
        assert event.exists() and (apps / APP_NAME).exists()
        assert ini.read_bytes() == original_ini
    assert event.read_bytes() == original_event
    assert cli_main(cmd) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert not event.exists() and not (apps / APP_NAME).exists()


def test_enable_reports_ini_sharing_conflict_without_replaying_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    apps = tmp_path / "Apps"
    uff = tmp_path / "User Files"
    uff.mkdir()
    ini = uff / "Origin.ini"
    original_ini = b"[Config]\nOgs1=UserEvent\nOgs3=OtherEvent\n"
    ini.write_bytes(original_ini)
    concurrent_ini = original_ini + b"Ogs7=ConcurrentUserEvent\n"
    event = uff / EVENT_FILE
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: apps)
    monkeypatch.setattr("origin_mcp.cli.origin_profile_apps_dir", lambda: apps)
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    original_replace = os.replace
    attempts = 0

    def fail_first_ini_replace(src: Path, dst: Path) -> None:
        nonlocal attempts
        if Path(dst) == ini:
            attempts += 1
            if attempts == 1:
                # A competing writer saves another event while replacement is
                # blocked, then releases its lock.
                ini.write_bytes(concurrent_ini)
                raise PermissionError("INI sharing violation")
        original_replace(src, dst)

    cmd = ["setup", "--origin-user-files", str(uff)]
    with monkeypatch.context() as locked:
        locked.setattr(os, "replace", fail_first_ini_replace)
        assert cli_main(cmd) == 1
    captured = capsys.readouterr()
    err = json.loads(captured.err)
    assert (
        not err["ok"] and "Could not update Origin startup registration" in err["error"]["message"]
    )
    assert "retry" in err["error"]["hint"]
    assert not captured.out
    assert attempts == 1
    assert ini.read_bytes() == concurrent_ini
    assert not event.exists()
    assert not list(uff.glob(".Origin.ini-*.tmp"))

    # Re-run the same command with the lock released. It must read the latest
    # INI, add precisely one managed startup event and preserve every other one.
    assert cli_main(cmd) == 0
    enabled = json.loads(capsys.readouterr().out)
    assert enabled["ok"] and enabled["auto_start"] is True
    expected = concurrent_ini.replace(b"[Config]\n", f"[Config]\nOgs2 = {EVENT_NAME}\n".encode())
    assert ini.read_bytes() == expected
    assert event.is_file()
    assert cli_main(cmd) == 0
    capsys.readouterr()
    assert ini.read_bytes() == expected


@pytest.mark.parametrize("concurrent_edit", [False, True])
@pytest.mark.parametrize("initially_bound", [False, True])
def test_revoke_reports_ini_write_failure_before_handler_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    concurrent_edit: bool,
    initially_bound: bool,
) -> None:
    apps = tmp_path / "Apps"
    uff = tmp_path / "User Files"
    uff.mkdir()
    ini = uff / "Origin.ini"
    original_ini = b"[Config]\nOgs1=UserEvent\n"
    ini.write_bytes(original_ini)
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: apps)
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    install_bridge_apps(apps, auto_start=True, origin_user_files=uff)
    binding = apps / BINDING_FILE
    if not initially_bound:
        binding.unlink()  # represent an installation predating the profile binding
    prior_binding = binding.read_bytes() if initially_bound else None
    event = uff / EVENT_FILE
    registered_ini, handler = ini.read_bytes(), event.read_bytes()
    added_event = b"Ogs4=ConcurrentEvent\n" if concurrent_edit else b""
    original_replace = os.replace
    attempts = 0

    def fail_first_replace(src: Path, dst: Path) -> None:
        nonlocal attempts
        assert dst == ini
        attempts += 1
        if attempts == 1:
            # Another process writes after the sharing conflict. Replaying the
            # old temporary INI would silently erase its new startup event.
            if concurrent_edit:
                ini.write_bytes(registered_ini + added_event)
            raise PermissionError("INI sharing violation")
        original_replace(src, dst)

    cmd = ["uninstall-bridge", "--apps-dir", str(apps), "--origin-user-files", str(uff)]
    with monkeypatch.context() as locked:
        locked.setattr(os, "replace", fail_first_replace)
        assert cli_main(cmd) == 1
    err = json.loads(capsys.readouterr().err)
    assert (
        not err["ok"] and "Could not revoke Origin startup registration" in err["error"]["message"]
    )
    assert "retry" in err["error"]["hint"]
    assert attempts == 1
    assert ini.read_bytes() == registered_ini + added_event
    assert event.read_bytes() == handler
    assert binding.exists() is initially_bound
    if initially_bound:
        assert binding.read_bytes() == prior_binding
    assert not list(uff.glob(".Origin.ini-*.tmp"))

    # A fresh explicit retry must use the current INI and preserve both events.
    assert cli_main(cmd) == 0
    revoked = json.loads(capsys.readouterr().out)
    assert revoked["steps"]["startup_registration"] == "complete"
    assert revoked["startup_event_retained"] is False
    assert not (apps / APP_NAME).exists()
    assert ini.read_bytes() == original_ini + added_event
    assert not event.exists()
    assert not binding.exists()


def test_fresh_autostart_rejects_case_only_apps_alias_before_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    correct = tmp_path / "Runtime Apps"
    wrong = tmp_path / "runtime apps"
    uff = tmp_path / "Origin User Files"
    uff.mkdir()
    ini = uff / "Origin.ini"
    original = b"[Config]\nOgs1=UserEvent\n"
    ini.write_bytes(original)
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: correct)
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    base = ["install-bridge", "--auto-start", "--origin-user-files", str(uff)]
    assert not correct.exists() and not wrong.exists()
    # Case-only mismatch must not create any App files or register the hook.
    assert cli_main([*base, "--apps-dir", str(wrong)]) == 1
    err = json.loads(capsys.readouterr().err)["error"]
    assert err["details"]["origin_apps_dir"] == str(correct)
    assert not correct.exists() and not wrong.exists() and ini.read_bytes() == original
    assert not (uff / EVENT_FILE).exists()
    # The same is true of an environment override.
    monkeypatch.setenv("ORIGIN_MCP_APPS_DIR", str(wrong))
    assert cli_main(base) == 1
    capsys.readouterr()
    assert not correct.exists() and not wrong.exists() and ini.read_bytes() == original
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR")
    # The verified runtime directory is the actual final destination on success.
    assert cli_main([*base, "--apps-dir", str(correct)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert Path(result["apps_dir"]) == correct.resolve()
    assert (correct / APP_NAME / "autostart_bridge.py").is_file()
    assert (uff / EVENT_FILE).is_file()
    assert EVENT_NAME in ini.read_text()


def test_existing_apps_alias_uses_confirmed_runtime_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    correct = tmp_path / "Runtime Apps"
    correct.mkdir()
    alias = tmp_path / "Alias Apps"
    try:
        alias.symlink_to(correct, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlink unavailable")
    uff = tmp_path / "User Files"
    uff.mkdir()
    (uff / "Origin.ini").write_bytes(b"[Config]\nOgs1=UserEvent\n")
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: correct)
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    result = install_bridge_apps(alias, auto_start=True, origin_user_files=uff)
    assert result.apps_dir == correct.resolve()
    assert (correct / APP_NAME / "autostart_bridge.py").is_file()


def test_release_metadata_and_cli_versions_match(capsys: pytest.CaptureFixture[str]) -> None:
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    lock = tomllib.loads((root / "uv.lock").read_text(encoding="utf-8"))
    locked = next(pkg for pkg in lock["package"] if pkg["name"] == "origin-mcp")
    assert project["project"]["version"] == locked["version"] == __version__ == BRIDGE_VERSION
    for name in ("README.md", "README.zh-CN.md"):
        readme = (root / name).read_text(encoding="utf-8")
        assert "uv tool install --force git+https://github.com/crack-time/origin-mcp@" in readme
        assert "origin-mcp setup --origin-user-files" in readme
        assert "origin-mcp doctor" in readme
    with pytest.raises(SystemExit) as version_exit:
        cli_main(["--version"])
    assert version_exit.value.code == 0
    assert capsys.readouterr().out.strip() == f"origin-mcp {__version__}"


@pytest.mark.parametrize("locked_step", ["app_registration", "bridge_files"])
def test_uninstall_partial_cleanup_can_retry_preserving_other_apps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    locked_step: str,
) -> None:
    apps, uff = tmp_path / "Apps", tmp_path / "User Files"
    uff.mkdir()
    ini = uff / "Origin.ini"
    original = b"[Config]\nOgs1=OtherEvent\n"
    ini.write_bytes(original)
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: apps)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    installed = install_bridge_apps(apps, auto_start=True, origin_user_files=uff)
    opx = apps / "OPXList.xml"
    root = ET.Element("OriginStorage")
    tree = ET.ElementTree(root)
    root.append(_legacy_package(APP_NAME, 98700))
    root.append(ET.Element("Package", {"Label": "OtherApp", "PkgID": "555"}))
    tree.write(opx, encoding="utf-8")
    real_replace, real_unlink = os.replace, Path.unlink
    calls = 0

    def locked_replace(src: Path, dst: Path) -> None:
        nonlocal calls
        if Path(dst) == opx:
            calls += 1
            newer = ET.parse(opx)
            newer.getroot().append(ET.Element("Package", {"Label": "Concurrent", "PkgID": "556"}))
            newer.write(opx, encoding="utf-8")
            raise PermissionError("sharing conflict")
        real_replace(src, dst)

    def locked_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == installed.app_dir / "autostart_bridge.py":
            raise PermissionError("sharing conflict")
        real_unlink(path, *args, **kwargs)

    cmd = ["uninstall-bridge", "--apps-dir", str(apps), "--origin-user-files", str(uff)]
    with monkeypatch.context() as locked:
        if locked_step == "app_registration":
            locked.setattr(os, "replace", locked_replace)
        else:
            locked.setattr(Path, "unlink", locked_unlink)
        assert cli_main(cmd) == 1
    partial = json.loads(capsys.readouterr().err)
    assert partial["failed_step"] == locked_step
    assert partial["steps"]["startup_registration"] == "complete"
    assert partial["client_config"] == partial["mcp_package"] == "pending"
    assert ini.read_bytes() == original
    assert (installed.app_dir / BRIDGE_MANIFEST).exists()
    if locked_step == "app_registration":
        assert calls == 1
        assert "Concurrent" in opx.read_text()
    assert cli_main(cmd) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    assert not installed.app_dir.exists()
    labels = [p.get("Label") for p in ET.parse(opx).getroot().findall("Package")]
    assert labels == (
        ["OtherApp", "Concurrent"] if locked_step == "app_registration" else ["OtherApp"]
    )


def test_uninstall_retains_dangling_startup_link(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps, uff = tmp_path / "Apps", tmp_path / "User Files"
    uff.mkdir()
    ini = uff / "Origin.ini"
    original = b"[Config]\nOgs1=OtherEvent\n"
    ini.write_bytes(original)
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: apps)
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    install_bridge_apps(apps, auto_start=True, origin_user_files=uff)
    event = uff / EVENT_FILE
    event.unlink()
    try:
        event.symlink_to(uff / "missing")
    except OSError:
        pytest.skip("symlink unavailable")
    _, retained = revoke_bridge_autostart(uff)
    assert retained and event.is_symlink() and ini.read_bytes() == original


def test_uninstall_preserves_unrecognized_app_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    apps, uff = tmp_path / "Apps", tmp_path / "User Files"
    uff.mkdir()
    ini = uff / "Origin.ini"
    original = b"[Config]\nOgs1=OtherEvent\n"
    ini.write_bytes(original)
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: apps)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    installed = install_bridge_apps(apps, auto_start=True, origin_user_files=uff)
    user_file = installed.app_dir / "notes.txt"
    user_file.write_bytes(b"user content")
    cmd = ["uninstall-bridge", "--apps-dir", str(apps), "--origin-user-files", str(uff)]
    assert cli_main(cmd) == 1
    err = json.loads(capsys.readouterr().err)
    assert err["failed_step"] == "bridge_files"
    assert user_file.read_bytes() == b"user content"
    assert (installed.app_dir / BRIDGE_MANIFEST).exists()
    assert ini.read_bytes() == original


def test_installation_lock_ownership_and_crash_recovery(tmp_path: Path) -> None:
    import signal
    import socket

    apps = tmp_path / "Apps"
    apps.mkdir()
    lock = apps / LOCK_FILE

    # Normal acquire/release removes the lock file cleanly.
    with installation_lock(apps):
        assert lock.is_file()
        holder = json.loads(lock.read_text(encoding="utf-8"))
        assert holder["os"] == os.name and holder["pid"] == os.getpid()
        # Contention from another acquirer fails cleanly with holder details.
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import pathlib, sys\n"
                "from origin_mcp.bridge.installation import installation_lock\n"
                "from origin_mcp.protocol import OriginMCPError\n"
                "try:\n"
                "    with installation_lock(pathlib.Path(sys.argv[1])): sys.exit(2)\n"
                "except OriginMCPError as e:\n"
                "    assert e.details['holder']['pid'] == int(sys.argv[2])\n",
                str(apps),
                str(os.getpid()),
            ],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        )
        assert proc.returncode == 0, proc.stderr
    assert not lock.exists()

    # Empty initializing lock file and invalid content must never be stolen.
    lock.write_bytes(b"")
    with pytest.raises(OriginMCPError, match="busy") as init_exc, installation_lock(apps):
        pass
    assert init_exc.value.details["reason"] == "initializing"
    assert lock.read_bytes() == b""
    lock.write_bytes(b"not-json")
    with (
        pytest.raises(OriginMCPError, match="Unexpected installer lock content"),
        installation_lock(apps),
    ):
        pass
    assert lock.read_bytes() == b"not-json"

    # Cross-OS lock file must never be blindly stolen and reports holder details.
    other_os = "nt" if os.name != "nt" else "posix"
    cross_record = {
        "version": 1,
        "token": "a" * 32,
        "os": other_os,
        "host": socket.gethostname(),
        "pid": 999999,
        "created_at": 1.0,
    }
    lock.write_text(json.dumps(cross_record), encoding="utf-8")
    with (
        pytest.raises(OriginMCPError, match="another environment") as cross_exc,
        installation_lock(apps),
    ):
        pass
    assert cross_exc.value.details["holder"]["os"] == other_os
    assert lock.exists()
    lock.unlink()

    # Release must never unlink a lock whose ownership token changed.
    replacement = {
        **cross_record,
        "token": "b" * 32,
        "os": os.name,
        "pid": os.getpid(),
    }
    with installation_lock(apps):
        lock.write_text(json.dumps(replacement), encoding="utf-8")
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "b" * 32
    lock.unlink()

    # Hard-killed same-OS owner (SIGKILL on POSIX) is reclaimed cleanly.
    if os.name == "posix":
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import pathlib, sys, time; "
                "from origin_mcp.bridge.installation import installation_lock\n"
                "with installation_lock(pathlib.Path(sys.argv[1])):\n"
                "    print('LOCKED', flush=True); time.sleep(30)\n",
                str(apps),
            ],
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")},
        )
        assert child.stdout is not None and child.stdout.readline().strip() == "LOCKED"
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=5)
        assert lock.is_file()
        with installation_lock(apps):
            assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
        assert not lock.exists()


def test_install_binds_one_profile_until_full_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    apps = tmp_path / "Apps"
    a, b = tmp_path / "Profile A", tmp_path / "Profile B"
    original = b"[Config]\nOgs1=UserEvent\n"
    for profile in (a, b):
        profile.mkdir()
        (profile / "Origin.ini").write_bytes(original)
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: apps)
    monkeypatch.setattr("origin_mcp.cli.origin_profile_apps_dir", lambda: apps)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    base = ["install-bridge", "--replace", "--auto-start", "--apps-dir", str(apps)]
    setup = ["setup", "--origin-user-files", str(a)]
    apps.mkdir()
    binding = apps / BINDING_FILE
    binding.write_bytes(b"")  # Interrupted exclusive create by the released installer.
    real_replace = os.replace

    def interrupt_binding(src: Path, dst: Path) -> None:
        if Path(dst) == binding:
            assert Path(src).name == "binding"
            Path(src).write_bytes(b'{"origin_user_files":')
            raise SystemExit(77)
        real_replace(src, dst)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(os, "replace", interrupt_binding)
        with pytest.raises(SystemExit) as exited:
            cli_main(setup)
        assert exited.value.code == 77
    assert binding.read_bytes() == b""
    assert not (apps / APP_NAME).exists() and not (a / EVENT_FILE).exists()
    assert list(apps.glob(".origin-mcp-refresh-*"))
    binding.write_bytes(b'{"origin_user_files":')
    assert cli_main(setup) == 0
    capsys.readouterr()
    assert not list(apps.glob(".origin-mcp-refresh-*"))
    # The installed App and registered handler corroborate this short old reservation.
    binding.write_bytes(b'{"origin_user_files":')
    assert cli_main(["setup", "--origin-user-files", str(b)]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == ErrorCode.PATH_STAGING_ERROR
    assert binding.read_bytes() == b'{"origin_user_files":'
    assert not (b / EVENT_FILE).exists()
    assert cli_main(setup) == 0
    capsys.readouterr()
    assert json.loads(binding.read_bytes())["origin_user_files"] == str(a)
    assert cli_main(["uninstall-bridge", "--origin-user-files", str(a)]) == 0
    capsys.readouterr()

    # Pre-autostart modern App (no Origin.ini registration yet): short prefix is
    # ambiguous and must fail closed; complete quoted path prefix recovers only for A.
    install_bridge_apps(apps)
    binding.write_bytes(b'{"origin_user_files":')
    assert cli_main(setup) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == ErrorCode.PATH_STAGING_ERROR
    assert binding.read_bytes() == b'{"origin_user_files":'
    assert not (a / EVENT_FILE).exists()
    path_prefix = Installation._reservation(a).rsplit(b',"stopped":', 1)[0]
    binding.write_bytes(path_prefix)
    assert cli_main(["setup", "--origin-user-files", str(b)]) == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == ErrorCode.PATH_STAGING_ERROR
    assert binding.read_bytes() == path_prefix and not (b / EVENT_FILE).exists()
    assert cli_main(setup) == 0
    capsys.readouterr()
    assert json.loads(binding.read_bytes())["origin_user_files"] == str(a)
    assert cli_main(["uninstall-bridge", "--origin-user-files", str(a)]) == 0
    capsys.readouterr()

    # Legacy package.ini App with truncated binding cannot be safely associated.
    legacy = apps / APP_NAME
    legacy.mkdir()
    (legacy / "package.ini").write_text(
        "[Package]\nID=98700\nName=Origin MCP Bridge\nAuthor=origin-mcp\n",
        encoding="utf-8",
    )
    binding.write_bytes(path_prefix)
    assert cli_main(setup) == 1
    assert "legacy Gallery App" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert binding.read_bytes() == path_prefix
    (legacy / "package.ini").unlink()
    legacy.rmdir()
    binding.unlink()

    foreign = apps / APP_NAME
    foreign.mkdir()
    user_data = foreign / "not-our-app.ini"
    user_data.write_bytes(b"foreign")
    assert cli_main(setup) == 1
    assert "Cannot verify ownership" in json.loads(capsys.readouterr().err)["error"]["message"]
    assert user_data.read_bytes() == b"foreign"
    assert not binding.exists()
    user_data.unlink()
    foreign.rmdir()

    assert cli_main([*base, "--origin-user-files", str(a)]) == 0
    capsys.readouterr()
    # Equivalent spelling must satisfy filesystem identity, not string equality.
    assert cli_main([*base, "--origin-user-files", str(a / ".." / a.name)]) == 0
    capsys.readouterr()
    before_ini = (a / "Origin.ini").read_bytes()
    before_app = {p.relative_to(apps): p.read_bytes() for p in apps.rglob("*") if p.is_file()}
    assert cli_main([*base, "--origin-user-files", str(b)]) == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "fully uninstall" in error["message"]
    assert (a / "Origin.ini").read_bytes() == before_ini
    assert (a / EVENT_FILE).exists()
    assert (b / "Origin.ini").read_bytes() == original
    assert not (b / EVENT_FILE).exists()
    assert {
        p.relative_to(apps): p.read_bytes() for p in apps.rglob("*") if p.is_file()
    } == before_app
    uninstall = ["uninstall-bridge", "--apps-dir", str(apps), "--origin-user-files"]
    assert cli_main([*uninstall, str(b)]) == 1
    assert json.loads(capsys.readouterr().err)["failed_step"] == "scope"
    assert cli_main([*uninstall, str(a)]) == 0
    capsys.readouterr()
    assert not (apps / BINDING_FILE).exists()
    assert cli_main([*base, "--origin-user-files", str(b)]) == 0
    assert (b / EVENT_FILE).exists() and not (a / EVENT_FILE).exists()
