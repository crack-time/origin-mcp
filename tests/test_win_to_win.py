"""Comprehensive regression tests for native Windows (Win-to-Win) compatibility."""

from __future__ import annotations

import asyncio
import json
import logging
import ntpath
import os
import shutil
import socket
import stat
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path, PureWindowsPath
from typing import Any

import pytest

from origin_mcp import bridge_client as bridge_client_mod
from origin_mcp import paths as paths_mod
from origin_mcp import protocol as protocol_mod
from origin_mcp.bridge import ux as bridge_ux
from origin_mcp.bridge import wire as bridge_wire
from origin_mcp.bridge.dispatcher import ThreadPumpDispatcher
from origin_mcp.bridge.installer import APP_NAME, START_APP_NAME, install_bridge_apps
from origin_mcp.bridge.server import OriginBridgeServer
from origin_mcp.bridge.ux import default_bridge_log_path
from origin_mcp.bridge.wire import default_bridge_handshake_path, write_handshake_atomic
from origin_mcp.bridge_client import OriginBridgeClient
from origin_mcp.cli import _configure_stdio_utf8
from origin_mcp.cli import main as cli_main
from origin_mcp.paths import (
    _cleanup_staging_dir,
    _safe_filename,
    _to_windows_short_path,
    default_apps_dir,
    default_handshake_path,
    default_preview_dir,
    default_windows_temp_dir,
    detect_runtime_mode,
    detect_windows_user,
    is_windows,
    is_wsl,
    stage_file_for_origin,
    stage_output_dir,
    to_local_path,
    to_origin_windows_path,
    windows_to_wsl_path,
    wsl_to_windows_path,
)
from origin_mcp.protocol import (
    ErrorCode,
    HandshakeInfo,
    OriginMCPError,
)
from origin_mcp.protocol import write_handshake_atomic as write_protocol_handshake_atomic
from origin_mcp.server import TOOL_NAMES, create_server
from origin_mcp.tools import implementations as impl
from origin_mcp.tools.models import (
    ColumnMetadataSpec,
    CurveStyleSpec,
    DerivedColumnSpec,
    LabelSpec,
    LayerComposeSpec,
    LayerStyleSpec,
    PlotBindingSpec,
    RowRangeSpec,
)
from test_tools_mock_bridge import StrictMockOriginRuntime


def _forbid_wslpath(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail immediately if any code attempts to invoke `wslpath` on native Windows."""

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"wslpath/subprocess must NEVER be called on Windows: {args} {kwargs}")

    monkeypatch.setattr(paths_mod, "_run_wslpath", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)


def _clear_origin_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "ORIGIN_MCP_TEMP_DIR",
        "ORIGIN_MCP_APPS_DIR",
        "ORIGIN_MCP_BRIDGE_HANDSHAKE",
        "ORIGIN_MCP_PREVIEW_DIR",
        "ORIGIN_MCP_WIN_USER",
    ):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# 1. Runtime mode detection
# ---------------------------------------------------------------------------


def test_runtime_mode_win_to_win_precedence_over_wsl_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Native Windows always reports win-to-win and is_wsl=False, even if WSL env leaks."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-24.04")
    monkeypatch.setenv("WSL_INTEROP", "/run/WSL/1_interop")

    assert is_windows() is True
    assert is_wsl() is False
    assert detect_runtime_mode() == "win-to-win"


def test_runtime_mode_wsl_to_win_and_other(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify wsl-to-win and other runtime mode detection when not on Windows."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-24.04")

    assert is_windows() is False
    assert is_wsl() is True
    assert detect_runtime_mode() == "wsl-to-win"

    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    assert is_windows() is False
    assert is_wsl() is False
    assert detect_runtime_mode() == "other"


# ---------------------------------------------------------------------------
# 2. Native Windows default path helpers (never touch /mnt/c or /tmp)
# ---------------------------------------------------------------------------


def test_windows_default_paths_use_windows_env_vars_never_mnt_or_tmp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All default path helpers resolve under Windows env vars with PureWindowsPath semantics."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt")

    existing_dirs = {
        r"C:\Users\alice\AppData\Local\Temp",
        r"C:\Users\alice\AppData\Local\TempFallback",
    }

    class _MockWindowsPath(PureWindowsPath):
        def is_dir(self) -> bool:
            return str(self) in existing_dirs

    # On a Linux host, pathlib.WindowsPath cannot be constructed directly when os.name == "nt";
    # substituting a PureWindowsPath subclass exercises genuine Windows path & is_dir() semantics.
    monkeypatch.setattr(paths_mod, "Path", _MockWindowsPath)
    monkeypatch.setattr(bridge_wire, "Path", _MockWindowsPath)
    monkeypatch.setattr(bridge_ux, "Path", _MockWindowsPath)
    monkeypatch.setenv("USERNAME", "alice")
    monkeypatch.setenv("USERPROFILE", r"C:\Users\alice")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\alice\AppData\Local")
    monkeypatch.setenv("TEMP", r"C:\Users\alice\AppData\Local\Temp")
    monkeypatch.setenv("TMP", r"C:\Users\alice\AppData\Local\TempFallback")

    assert detect_windows_user() == "alice"

    temp_dir = default_windows_temp_dir()
    apps_dir = default_apps_dir()
    hs_path = default_handshake_path()
    preview_dir = default_preview_dir()

    assert str(temp_dir) == r"C:\Users\alice\AppData\Local\Temp"
    assert str(apps_dir) == r"C:\Users\alice\AppData\Local\OriginLab\Apps"
    assert str(hs_path) == r"C:\Users\alice\AppData\Local\Temp\origin-mcp\bridge.json"
    assert str(preview_dir) == r"C:\Users\alice\AppData\Local\Temp\origin-mcp-previews"

    for p in (temp_dir, apps_dir, hs_path, preview_dir):
        rendered = str(p)
        assert "/mnt/" not in rendered
        assert not rendered.startswith("/tmp")
        assert PureWindowsPath(rendered).drive == "C:"

    # Fallback to USERPROFILE when LOCALAPPDATA is absent, and TMP when TEMP is absent
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("TEMP", raising=False)
    monkeypatch.delenv("USERNAME", raising=False)
    assert detect_windows_user() == "alice"
    assert str(default_apps_dir()) == r"C:\Users\alice\AppData\Local\OriginLab\Apps"
    assert str(default_windows_temp_dir()) == r"C:\Users\alice\AppData\Local\TempFallback"
    assert str(default_preview_dir()) == (
        r"C:\Users\alice\AppData\Local\TempFallback\origin-mcp-previews"
    )

    # Explicit ORIGIN_MCP_* overrides work verbatim on native Windows
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", "D:/OriginTemp")
    monkeypatch.setenv("ORIGIN_MCP_APPS_DIR", "D:/OriginApps")
    monkeypatch.setenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", "D:/OriginTemp/custom/bridge.json")
    monkeypatch.setenv("ORIGIN_MCP_PREVIEW_DIR", "D:/OriginPreviews")

    assert str(default_windows_temp_dir()) == r"D:\OriginTemp"
    assert str(default_apps_dir()) == r"D:\OriginApps"
    assert str(default_handshake_path()) == r"D:\OriginTemp\custom\bridge.json"
    assert str(default_preview_dir()) == r"D:\OriginPreviews"

    # Embedded bridge wire & ux helpers also honor ORIGIN_MCP_TEMP_DIR
    assert str(default_bridge_handshake_path()) == r"D:\OriginTemp\custom\bridge.json"
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    assert str(default_bridge_handshake_path()) == r"D:\OriginTemp\origin-mcp\bridge.json"
    assert str(default_bridge_log_path()) == r"D:\OriginTemp\origin-mcp\bridge.log"


# ---------------------------------------------------------------------------
# 3. Path translation on native Windows (no wslpath, no /mnt/<drive>)
# ---------------------------------------------------------------------------


def test_windows_path_translation_never_calls_wslpath_and_handles_all_forms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify wsl_to_windows_path / to_origin_windows_path / to_local_path on native Windows."""
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(paths_mod, "Path", PureWindowsPath)

    # Simulate Windows os.path.abspath rooted at C:\Work
    monkeypatch.setattr(
        os.path,
        "abspath",
        lambda p: ntpath.normpath(ntpath.join(r"C:\Work", str(p).replace("/", "\\"))),
    )

    # Drive backslash, forward-slash, UNC, Chinese, and relative paths
    assert wsl_to_windows_path(r"C:\Users\alice\data.csv") == r"C:\Users\alice\data.csv"
    assert to_origin_windows_path("C:/Users/alice/sub/../data.csv") == r"C:\Users\alice\data.csv"
    assert to_origin_windows_path(r"E:\数据\电输运.csv") == r"E:\数据\电输运.csv"
    assert to_origin_windows_path("E:/数据/电输运.csv") == r"E:\数据\电输运.csv"
    assert to_origin_windows_path(r"\\fileserver\lab\dos\..\fe.csv") == r"\\fileserver\lab\fe.csv"
    assert to_origin_windows_path(r".\data.csv") == r"C:\Work\data.csv"
    assert to_origin_windows_path("sub/file.csv") == r"C:\Work\sub\file.csv"

    # windows_to_wsl_path / to_local_path keep native Windows paths (never /mnt/c)
    local_win = windows_to_wsl_path("C:/Users/alice/数据/电输运.csv")
    assert str(local_win) == r"C:\Users\alice\数据\电输运.csv"
    assert "/mnt/" not in str(local_win)

    local_rel = to_local_path(r".\outputs\fig1.png")
    assert str(local_rel) == r"C:\Work\outputs\fig1.png"
    assert "/mnt/" not in str(local_rel)


# ---------------------------------------------------------------------------
# 4. Staging Chinese files & Windows transient PermissionError retry cleanup
# ---------------------------------------------------------------------------


def test_stage_chinese_file_and_output_dir_on_windows_with_permission_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Stage Chinese CSV under %TEMP%\\origin-mcp-staging and handle Windows file-lock retries."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")

    win_temp = tmp_path / "WinTemp"
    win_temp.mkdir()
    monkeypatch.setenv("TEMP", str(win_temp))
    monkeypatch.setattr("time.sleep", lambda _s: None)

    src = tmp_path / "数据" / "电输运.csv"
    src.parent.mkdir(parents=True)
    src.write_text("Energy,DOS\n-5.0,0.1\n0.0,2.5\n5.0,0.2\n", encoding="utf-8")

    # 4a. Transient PermissionError on first 2 rmtree calls succeeds on 3rd attempt
    real_rmtree = shutil.rmtree
    attempts = {"count": 0}

    def _flaky_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
        if not kwargs.get("ignore_errors", False):
            attempts["count"] += 1
            if attempts["count"] <= 2:
                raise PermissionError(13, "WinError 32: file in use by Origin")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _flaky_rmtree)

    staged_dir_seen: Path | None = None
    with stage_file_for_origin(src) as staged:
        staged_dir_seen = staged.staging_dir
        assert staged_dir_seen.parent == win_temp / "origin-mcp-staging"
        assert staged.staged_local_path.name == "staged_file.csv"
        assert staged.staged_local_path.is_file()
        assert staged.staged_local_path.read_text(encoding="utf-8") == src.read_text(
            encoding="utf-8"
        )

    assert attempts["count"] == 3
    assert staged_dir_seen is not None
    assert not staged_dir_seen.exists()

    # 4b. Persistent PermissionError logs a warning and NEVER masks the tool result
    persistent_calls = {"count": 0}

    def _always_locked_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
        if not kwargs.get("ignore_errors", False):
            persistent_calls["count"] += 1
            raise PermissionError(13, "WinError 32: persistently locked")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _always_locked_rmtree)

    with caplog.at_level(logging.WARNING), stage_output_dir() as out_dir:
        assert out_dir.local_path.parent == win_temp / "origin-mcp-staging"
        (out_dir.local_path / "preview.png").write_bytes(b"fake")
        result_value = "tool-succeeded"

    assert result_value == "tool-succeeded"
    assert persistent_calls["count"] == 5
    assert any("remained locked" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 5. install_bridge_apps & CLI install-bridge --replace on native Windows
# ---------------------------------------------------------------------------


def test_install_bridge_replace_on_native_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify install-bridge --replace under %LOCALAPPDATA%\\OriginLab\\Apps on Windows."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")

    local_appdata = tmp_path / "LocalAppData"
    apps_dir = local_appdata / "OriginLab" / "Apps"
    apps_dir.mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))

    # Plant legacy app folder to verify --replace cleanup on Windows
    (apps_dir / START_APP_NAME).mkdir()
    (apps_dir / f"{START_APP_NAME}.opx").write_bytes(b"legacy")

    custom_hs = "C:/Users/alice/AppData/Local/Temp/origin-mcp/bridge.json"
    rc = cli_main(["install-bridge", "--replace", "--port", "47688", "--handshake", custom_hs])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["runtime_mode"] == "win-to-win"
    assert payload["apps_dir"] == str(apps_dir)
    assert payload["app_dir"] == str(apps_dir / APP_NAME)
    assert not (apps_dir / START_APP_NAME).exists()

    # Verify toggle_bridge.py embeds normalized backslash Windows handshake path
    toggle_py = (apps_dir / APP_NAME / "toggle_bridge.py").read_text(encoding="utf-8")
    assert r"C:\\Users\\alice\\AppData\\Local\\Temp\\origin-mcp\\bridge.json" in toggle_py
    assert "47688" in toggle_py
    assert "/mnt/c/" not in toggle_py

    # Verify CRLF OPXList.xml and valid XML registration
    opx_path = apps_dir / "OPXList.xml"
    raw_opx = opx_path.read_bytes()
    assert b"\r\n" in raw_opx
    assert b"\n" not in raw_opx.replace(b"\r\n", b"")
    tree = ET.parse(opx_path)
    pkgs = {p.attrib["Label"] for p in tree.getroot().findall("Package")}
    assert pkgs == {APP_NAME}

    # Direct API call also succeeds with replace=True
    res2 = install_bridge_apps(apps_dir, replace=True, port=47631)
    assert res2.app_dir == apps_dir / APP_NAME


# ---------------------------------------------------------------------------
# 6. origin-mcp doctor & UTF-8 stdio setup on native Windows
# ---------------------------------------------------------------------------


def test_doctor_and_utf8_stdio_on_native_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify doctor outputs runtime_mode=win-to-win, is_windows=True, is_wsl=False."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")

    win_temp = tmp_path / "WinTemp"
    win_temp.mkdir()
    local_appdata = tmp_path / "LocalAppData"
    apps_dir = local_appdata / "OriginLab" / "Apps"
    apps_dir.mkdir(parents=True)

    monkeypatch.setenv("USERNAME", "winresearcher")
    monkeypatch.setenv("TEMP", str(win_temp))
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))

    # UTF-8 stdio helper works safely even when streams lack .reconfigure
    _configure_stdio_utf8()

    # 6a. Disconnected doctor report
    rc_down = cli_main(["doctor"])
    assert rc_down == 1
    doc_down = json.loads(capsys.readouterr().out)
    assert doc_down["runtime_mode"] == "win-to-win"
    assert doc_down["is_windows"] is True
    assert doc_down["is_wsl"] is False
    assert doc_down["windows_user"] == "winresearcher"
    assert doc_down["windows_temp_dir"] == str(win_temp)
    assert doc_down["windows_temp_exists"] is True
    assert doc_down["preview_dir"] == str(win_temp / "origin-mcp-previews")
    assert doc_down["apps_dir"] == str(apps_dir)
    assert doc_down["apps_dir_exists"] is True
    assert doc_down["handshake_path"] == str(win_temp / "origin-mcp" / "bridge.json")
    assert doc_down["healthy"] is False
    assert "/mnt/c" not in json.dumps(doc_down)

    # 6b. Connected doctor report against a live loopback mock bridge at default Windows handshake
    hs_path = win_temp / "origin-mcp" / "bridge.json"
    server = OriginBridgeServer(
        runtime=StrictMockOriginRuntime(),
        dispatcher=ThreadPumpDispatcher(tick_interval_s=0.01),
        port=0,
        handshake_path=hs_path,
    )
    server.start()
    try:
        rc_up = cli_main(["doctor"])
        assert rc_up == 0
        doc_up = json.loads(capsys.readouterr().out)
        assert doc_up["runtime_mode"] == "win-to-win"
        assert doc_up["is_windows"] is True
        assert doc_up["is_wsl"] is False
        assert doc_up["healthy"] is True
        assert doc_up["handshake_exists"] is True
        assert doc_up["origin_status"]["connected"] is True
    finally:
        server.stop()


# ---------------------------------------------------------------------------
# 7. Full 12-tool end-to-end test under simulated native Windows (Win-to-Win)
# ---------------------------------------------------------------------------


class _WindowsVirtualDriveMockRuntime(StrictMockOriginRuntime):
    """Strict mock that translates virtual ``C:\\WinRoot\\...`` paths to a real tmp_path root."""

    def __init__(self, virtual_prefix: str, real_root: Path) -> None:
        super().__init__()
        self._virtual_prefix = virtual_prefix.rstrip("\\")
        self._real_root = real_root

    def _resolve_win_path(self, win_path: str) -> Path:
        norm = ntpath.normpath(win_path)
        prefix_lower = self._virtual_prefix.lower()
        if norm.lower().startswith(prefix_lower):
            rel = norm[len(self._virtual_prefix) :].lstrip("\\").replace("\\", "/")
            return self._real_root / rel
        return Path(win_path)

    def run_labtalk(
        self, script: str, *, capture_log: bool = True, read_only: bool = False
    ) -> dict[str, Any]:
        # Re-map virtual Windows drive paths inside impASC / expgraph to real tmp_path disk
        # while asserting Origin ALWAYS receives authentic Windows C:\... paths (no /tmp or /mnt).
        def _rewrite_fname(m: Any) -> str:
            raw_p = m.group(1)
            assert raw_p.startswith(self._virtual_prefix + "\\"), f"Expected Windows path: {raw_p}"
            return f'impASC fname:="{self._resolve_win_path(raw_p)}"'

        def _rewrite_exp(m: Any) -> str:
            raw_p = m.group(1)
            assert raw_p.startswith(self._virtual_prefix + "\\"), f"Expected Windows path: {raw_p}"
            return f'path:="{self._resolve_win_path(raw_p)}"'

        import re

        # Still validate the original unrewritten script (with C:\WinRoot\...) against strict rules!
        self._validate_strict_labtalk(script)
        rewritten = re.sub(r'impASC\s+fname:="([^"]+)"', _rewrite_fname, script)
        rewritten = re.sub(r'path:="([^"]+)"', _rewrite_exp, rewritten)
        return super().run_labtalk(rewritten, capture_log=capture_log, read_only=read_only)


def test_all_12_tools_end_to_end_simulated_win_to_win(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run all 12 MCP tools end-to-end under simulated native Windows with %TEMP% previews."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")

    win_temp = tmp_path / "Temp"
    win_temp.mkdir()
    monkeypatch.setenv("TEMP", str(win_temp))
    monkeypatch.setenv("USERNAME", "alice")

    # Wrap production wsl_to_windows_path so it still runs the real win-to-win code path
    # (proving wslpath is never invoked) and maps tmp_path onto virtual drive C:\WinRoot\...
    # so assert_labtalk_safe (LT014) runs unmodified on authentic Windows paths.
    virtual_prefix = r"C:\WinRoot"
    real_wsl_to_win = paths_mod.wsl_to_windows_path

    def _virtual_drive_wsl_to_win(path: str | Path, *, use_wslpath: bool = True) -> str:
        out = real_wsl_to_win(path, use_wslpath=use_wslpath)
        try:
            rel = Path(out).relative_to(tmp_path)
            rel_win = str(rel).replace("/", "\\")
            return ntpath.normpath(f"{virtual_prefix}\\{rel_win}")
        except ValueError:
            return out

    monkeypatch.setattr(paths_mod, "wsl_to_windows_path", _virtual_drive_wsl_to_win)
    assert paths_mod.wsl_to_windows_path(win_temp) == r"C:\WinRoot\Temp"

    hs_path = win_temp / "origin-mcp" / "bridge.json"
    runtime = _WindowsVirtualDriveMockRuntime(virtual_prefix, tmp_path)
    dispatcher = ThreadPumpDispatcher(tick_interval_s=0.01)
    server = OriginBridgeServer(
        runtime=runtime,
        dispatcher=dispatcher,
        port=0,
        handshake_path=hs_path,
    )
    server.start()
    client = OriginBridgeClient(handshake_path=hs_path, heartbeat_timeout_s=1.0)

    try:
        # Verify FastMCP exposes all 12 tools cleanly under win-to-win
        mcp = create_server(client=client)
        assert {t.name for t in asyncio.run(mcp.list_tools())} == set(TOOL_NAMES)

        # 1. origin_status
        st = impl.origin_status(client)
        assert st.connected is True
        assert st.origin_version == "10.40"

        # 2. origin_list_project
        listing = impl.origin_list_project(client)
        assert len(listing.graphs) == 1
        assert len(listing.workbooks) == 1

        # 3. origin_inspect_graph
        insp = impl.origin_inspect_graph(client, graph_name="Graph1")
        assert insp.nlayers == 2

        # 4. origin_import_table (Chinese filename staged into %TEMP%\origin-mcp-staging)
        csv_path = tmp_path / "实验数据" / "电输运.csv"
        csv_path.parent.mkdir(parents=True)
        csv_path.write_text(
            "Energy,DOS_0V,DOS_1V\n-5.0,0.1,0.2\n0.0,2.4,2.8\n5.0,0.3,0.4\n",
            encoding="utf-8",
        )
        imp = impl.origin_import_table(
            client,
            source_path=str(csv_path),
            folder="/DOS/Win",
            book_name="WinDOS",
            long_name="Win | DOS",
        )
        assert imp.short_name == "WinDOS1"
        assert imp.rows == 3
        assert list((win_temp / "origin-mcp-staging").iterdir()) == []

        # 5. origin_edit_worksheet
        edited = impl.origin_edit_worksheet(
            client,
            book_name="WinDOS1",
            derived_columns=[DerivedColumnSpec(formula="col(B) * 2", long_name="Scaled")],
            column_metadata=[ColumnMetadataSpec(column="C", designation="Y")],
            delete_rows=[RowRangeSpec(start_row=3, end_row=3)],
        )
        assert edited.cols == 4
        assert edited.rows == 2
        assert edited.rows_deleted == 1

        # 6. origin_compose_figure
        composed = impl.origin_compose_figure(
            client,
            folder="/DOS/WinFigs",
            long_name="Win_Fig1",
            layers=[
                LayerComposeSpec(
                    layer_index=1,
                    left_mm=12.0,
                    top_mm=5.6,
                    width_mm=33.0,
                    height_mm=33.0,
                    plots=[
                        PlotBindingSpec(
                            book_short_name="FeDOS1",
                            x_col="A",
                            y_col="B",
                            expected_x_first=-5.0,
                            expected_y_mid=3.2,
                        )
                    ],
                )
            ],
        )
        assert composed.nlayers == 1

        # 7. origin_style_layers
        styled = impl.origin_style_layers(
            client,
            graph_name=composed.short_name,
            layers=[
                LayerStyleSpec(
                    layer_index=1,
                    x_from=-5.0,
                    x_to=5.0,
                    x_inc=2.0,
                    x_minor_ticks=1,
                    curves=[CurveStyleSpec(plot_index=1, color_hex="#1A73E8", width_pt=1.05)],
                )
            ],
            check_corner_minor_ticks=True,
        )
        assert styled.styled_layers == [1]

        # 8. origin_place_labels
        placed = impl.origin_place_labels(
            client,
            graph_name="Graph1",
            run_pfit2l_first=True,
            labels=[LabelSpec(layer_index=1, name="winLbl", text="BCC Fe", x=0.0, dy_mm=5.0)],
        )
        assert placed.pfit2l_executed is True
        assert len(placed.labels) == 1

        # 9. origin_merge_graphs
        merged = impl.origin_merge_graphs(
            client,
            graph_names=["Graph1", composed.short_name],
            long_name="WinMerged",
        )
        assert merged.keep_sources is True

        # 10. origin_render_preview (output_path=None writes into %TEMP%\origin-mcp-previews)
        prev = impl.origin_render_preview(
            client,
            graph_name="Graph1",
            output_path=None,
            max_width_px=1200,
        )
        prev_path = Path(prev.image_path)
        assert prev_path.is_file()
        assert prev_path.parent == win_temp / "origin-mcp-previews"
        assert prev.pixel_width == 1200
        assert list((win_temp / "origin-mcp-staging").iterdir()) == []

        # 11. origin_export_figure (PNG + PDF)
        png_out = tmp_path / "exports" / "Fig1.png"
        exp_png = impl.origin_export_figure(
            client,
            graph_name="Graph1",
            output_path=str(png_out),
            dpi=300,
        )
        assert Path(exp_png.output_path).is_file()
        assert exp_png.format == "png"
        assert exp_png.dpi == 300
        assert exp_png.pixel_width is not None and exp_png.pixel_width > 0

        pdf_out = tmp_path / "exports" / "Fig1.pdf"
        exp_pdf = impl.origin_export_figure(
            client,
            graph_name="Graph1",
            output_path=str(pdf_out),
            fmt="pdf",
        )
        assert Path(exp_pdf.output_path).is_file()
        assert exp_pdf.format == "pdf"
        assert exp_pdf.dpi is None
        assert Path(exp_pdf.output_path).read_bytes().startswith(b"%PDF")
        assert list((win_temp / "origin-mcp-staging").iterdir()) == []

        # 12. origin_run_labtalk
        lt = impl.origin_run_labtalk(client, script='type "win-to-win ok";')
        assert lt.ok is True
        assert runtime.saved_project_calls == 0
    finally:
        dispatcher.resume()
        server.stop()


# ---------------------------------------------------------------------------
# 8. Blind-review regression tests (H1, H2, H3, M1, M2, L1)
# ---------------------------------------------------------------------------


def test_h1_readonly_source_staging_and_readonly_cleanup_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H1: copyfile avoids inheriting read-only bits, and cleanup clears read-only before retry."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("time.sleep", lambda _s: None)

    win_temp = tmp_path / "WinTemp"
    win_temp.mkdir()
    monkeypatch.setenv("TEMP", str(win_temp))

    src = tmp_path / "readonly_raw.csv"
    src.write_text("x,y\n1,2\n", encoding="utf-8")
    os.chmod(src, stat.S_IREAD)

    try:
        with stage_file_for_origin(src) as staged:
            # Staged copy must be owner-writable (not inheriting 0o444 read-only mode).
            mode = staged.staged_local_path.stat().st_mode
            assert bool(mode & stat.S_IWRITE)
            staged_dir = staged.staging_dir
        assert not staged_dir.exists()
    finally:
        os.chmod(src, stat.S_IREAD | stat.S_IWRITE)

    # Simulate a read-only file inside a staging dir causing initial PermissionError on rmtree.
    ro_dir = win_temp / "origin-mcp-staging" / "ro_case"
    ro_sub = ro_dir / "nested"
    ro_sub.mkdir(parents=True)
    ro_file = ro_sub / "locked.csv"
    ro_file.write_text("a,b\n", encoding="utf-8")
    os.chmod(ro_file, stat.S_IREAD)

    real_rmtree = shutil.rmtree
    calls = {"n": 0}

    def _fail_until_writable(path: Any, *args: Any, **kwargs: Any) -> None:
        if not kwargs.get("ignore_errors", False):
            calls["n"] += 1
            if not (ro_file.stat().st_mode & stat.S_IWRITE):
                raise PermissionError(13, "WinError 5: Access is denied")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _fail_until_writable)
    _cleanup_staging_dir(ro_dir)
    assert calls["n"] == 2
    assert not ro_dir.exists()


def test_h2_unified_windows_temp_resolution_with_tmpdir_and_invalid_temp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """H2: TMPDIR does not split handshake paths; missing TEMP cleanly falls back to valid TMP."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")

    tmpdir_dir = tmp_path / "GitBashTmpDir"
    temp_dir = tmp_path / "WinTemp"
    tmp_dir = tmp_path / "WinTmpFallback"
    tmpdir_dir.mkdir()
    temp_dir.mkdir()
    tmp_dir.mkdir()

    # Case A: TMPDIR is set alongside valid TEMP -> all helpers agree on TEMP (not TMPDIR).
    monkeypatch.setenv("TMPDIR", str(tmpdir_dir))
    monkeypatch.setenv("TEMP", str(temp_dir))
    monkeypatch.setenv("TMP", str(tmp_dir))

    assert default_windows_temp_dir() == temp_dir
    assert default_preview_dir() == temp_dir / "origin-mcp-previews"
    assert default_handshake_path() == temp_dir / "origin-mcp" / "bridge.json"
    assert default_bridge_handshake_path() == temp_dir / "origin-mcp" / "bridge.json"
    assert default_bridge_log_path() == temp_dir / "origin-mcp" / "bridge.log"

    # Case B: TEMP points to a non-existent directory -> all helpers fall back to valid TMP.
    monkeypatch.setenv("TEMP", str(tmp_path / "DoesNotExistTemp"))
    assert default_windows_temp_dir() == tmp_dir
    assert default_preview_dir() == tmp_dir / "origin-mcp-previews"
    assert default_handshake_path() == tmp_dir / "origin-mcp" / "bridge.json"
    assert default_bridge_handshake_path() == tmp_dir / "origin-mcp" / "bridge.json"
    assert default_bridge_log_path() == tmp_dir / "origin-mcp" / "bridge.log"


def test_h3_os_replace_retries_and_install_bridge_replace_error_wrapping(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """H3: Transient PermissionError retries on os.replace & install-bridge; persistent wraps."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("time.sleep", lambda _s: None)

    # 3a. Transient PermissionError on os.replace recovers in bridge/wire.py and protocol.py.
    real_replace = os.replace
    replace_calls = {"n": 0}

    def _flaky_replace(src: Any, dst: Any) -> None:
        replace_calls["n"] += 1
        if replace_calls["n"] in (1, 2, 4):
            raise PermissionError(13, "WinError 32: file locked by antivirus")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_replace)

    hs1 = tmp_path / "wire_bridge.json"
    write_handshake_atomic(hs1, {"ok": True})
    assert hs1.is_file()
    assert replace_calls["n"] == 3

    hs2 = tmp_path / "proto_bridge.json"
    info = HandshakeInfo(
        port=47631,
        token="a" * 64,
        pid=1234,
        started_at="2026-12-29T00:00:00Z",
    )
    write_protocol_handshake_atomic(hs2, info)
    assert hs2.is_file()
    assert replace_calls["n"] == 5

    # Restore os.replace for installer tests below
    monkeypatch.setattr(os, "replace", real_replace)

    # 3b. install_bridge_apps(replace=True) recovers from transient PermissionError + readonly file
    apps_dir = tmp_path / "Apps"
    install_bridge_apps(apps_dir, replace=True)
    ro_script = apps_dir / APP_NAME / "toggle_bridge.py"
    os.chmod(ro_script, stat.S_IREAD)

    real_rmtree = shutil.rmtree
    rm_calls = {"n": 0}

    def _transient_rm(path: Any, *args: Any, **kwargs: Any) -> None:
        rm_calls["n"] += 1
        if rm_calls["n"] == 1:
            raise PermissionError(13, "WinError 5: transient lock")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _transient_rm)
    res = install_bridge_apps(apps_dir, replace=True)
    assert res.app_dir == apps_dir / APP_NAME
    assert rm_calls["n"] == 2

    # 3c. Persistent PermissionError raises OriginMCPError(PATH_STAGING_ERROR) + clean CLI JSON
    def _always_fail_rm(path: Any, *args: Any, **kwargs: Any) -> None:
        raise PermissionError(13, "WinError 32: Origin holds file open")

    monkeypatch.setattr(shutil, "rmtree", _always_fail_rm)
    with pytest.raises(OriginMCPError) as exc_info:
        install_bridge_apps(apps_dir, replace=True)
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR
    assert exc_info.value.hint is not None
    assert "Origin" in exc_info.value.hint

    rc = cli_main(["install-bridge", "--apps-dir", str(apps_dir), "--replace"])
    assert rc == 1
    err_payload = json.loads(capsys.readouterr().err)
    assert err_payload["ok"] is False
    assert err_payload["error"]["code"] == "PATH_STAGING_ERROR"


def test_m1_short_path_fallback_and_doctor_ascii_safe_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """M1: GetShortPathNameW converts non-ASCII Windows paths and doctor flags non-ASCII TEMP."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")

    short_result = r"C:\Users\ZHANGS~1\AppData\Local\Temp\origin-mcp-staging\abc\staged_file.csv"

    class _ShortNameFn:
        def __init__(self, target: str) -> None:
            self._target = target
            self.argtypes: Any = None
            self.restype: Any = None

        def __call__(self, long_path: str, buf: Any, buf_len: int) -> int:
            assert self.argtypes is not None and self.restype is not None
            if not self._target:
                return 0
            if buf is None or buf_len == 0:
                return len(self._target) + 1
            buf.value = self._target
            return len(self._target)

    class _FakeKernel32:
        def __init__(self, target: str) -> None:
            self.GetShortPathNameW = _ShortNameFn(target)

    non_ascii_win = r"C:\Users\张三\AppData\Local\Temp\origin-mcp-staging\abc\staged_file.csv"
    converted = _to_windows_short_path(non_ascii_win, kernel32=_FakeKernel32(short_result))
    assert converted == short_result
    assert converted.isascii()

    # If 8.3 short names are disabled (returns 0), returns original path cleanly.
    unchanged = _to_windows_short_path(non_ascii_win, kernel32=_FakeKernel32(""))
    assert unchanged == non_ascii_win

    # Verify doctor reports windows_temp_ascii_safe=True for ASCII TEMP and False + hint otherwise.
    ascii_temp = tmp_path / "AsciiTemp"
    ascii_temp.mkdir()
    monkeypatch.setenv("TEMP", str(ascii_temp))
    cli_main(["doctor"])
    doc_ascii = json.loads(capsys.readouterr().out)
    assert doc_ascii["windows_temp_ascii_safe"] is True
    assert "windows_temp_hint" not in doc_ascii

    zh_temp = tmp_path / "张三Temp"
    zh_temp.mkdir()
    monkeypatch.setenv("TEMP", str(zh_temp))
    cli_main(["doctor"])
    doc_zh = json.loads(capsys.readouterr().out)
    assert doc_zh["windows_temp_ascii_safe"] is False
    assert r"ORIGIN_MCP_TEMP_DIR=C:\OriginMCPTemp" in doc_zh["windows_temp_hint"]


def test_m2_winsock_oserror_maps_to_bridge_unreachable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M2: Non-ConnectionError Winsock OSError (e.g. WSAENETRESET 10052) -> BRIDGE_UNREACHABLE."""
    hs_path = tmp_path / "bridge.json"
    info = HandshakeInfo(
        port=47631,
        token="b" * 64,
        pid=4321,
        started_at="2026-12-29T00:00:00Z",
    )
    protocol_mod.write_handshake_atomic(hs_path, info)

    class _DummySocket:
        def __enter__(self) -> _DummySocket:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def settimeout(self, _t: float) -> None:
            return None

    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_kw: _DummySocket())

    def _raise_wsaenetreset(*_a: Any, **_kw: Any) -> None:
        raise OSError(10052, "WSAENETRESET: Network dropped connection on reset")

    monkeypatch.setattr(bridge_client_mod, "send_frame", _raise_wsaenetreset)

    client = OriginBridgeClient(handshake_path=hs_path)
    with pytest.raises(OriginMCPError) as exc_info:
        client.heartbeat()
    assert exc_info.value.code == ErrorCode.BRIDGE_UNREACHABLE
    assert "WSAENETRESET" in exc_info.value.message


def test_l1_windows_path_edge_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    """L1: Whitespace stripping, /// vs // UNC, root USERPROFILE, reserved names, drive-only env."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt")

    class _MockWinPath(PureWindowsPath):
        @classmethod
        def home(cls) -> _MockWinPath:
            return cls(r"C:\Users\fallback")

    monkeypatch.setattr(paths_mod, "Path", _MockWinPath)

    # 1. Whitespace-only path rejected; surrounding whitespace stripped
    with pytest.raises(OriginMCPError) as exc_info:
        wsl_to_windows_path("   ")
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR
    assert wsl_to_windows_path("  C:/Users/alice/a.csv  ") == r"C:\Users\alice\a.csv"

    # 2. Forward-slash UNC ("//server/share") works, while "///foo/bar" is NOT treated as UNC
    assert wsl_to_windows_path("//fileserver/share/data.csv") == r"\\fileserver\share\data.csv"
    monkeypatch.setattr(
        os.path,
        "abspath",
        lambda p: ntpath.normpath(ntpath.join(r"C:\Work", str(p).lstrip("/").replace("/", "\\"))),
    )
    triple = wsl_to_windows_path("///foo/bar")
    assert not triple.startswith(r"\\")

    # 3. USERPROFILE="C:\\" falls through cleanly instead of returning ""
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setenv("USERPROFILE", "C:\\")
    assert detect_windows_user() == "fallback"

    # 4. Windows reserved device names get prefixed with staged_
    assert _safe_filename("CON.csv") == "staged_CON.csv"
    assert _safe_filename("nul.dat") == "staged_nul.dat"
    assert _safe_filename("COM1.txt") == "staged_COM1.txt"
    assert _safe_filename("lpt9.csv") == "staged_lpt9.csv"
    assert _safe_filename("AUX.extra.csv") == "staged_AUX.extra.csv"
    assert _safe_filename("PRN.csv") == "staged_PRN.csv"

    # 5. Drive-only env var (" C: ") becomes root "C:\\", not drive-relative "C:origin-mcp"
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", "  C:  ")
    assert str(default_windows_temp_dir()) == "C:\\"
    assert str(default_handshake_path()) == r"C:\origin-mcp\bridge.json"
