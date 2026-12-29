"""Regression tests for native Windows (Win-to-Win) compatibility."""

from __future__ import annotations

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
from origin_mcp.bridge.installer import APP_NAME, START_APP_NAME, install_bridge_apps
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
from origin_mcp.protocol import ErrorCode, HandshakeInfo, OriginMCPError
from origin_mcp.protocol import write_handshake_atomic as write_protocol_handshake_atomic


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


def test_runtime_mode_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Native Windows takes precedence over leaked WSL env; Linux/macOS classify cleanly."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-24.04")
    monkeypatch.setenv("WSL_INTEROP", "/run/WSL/1_interop")
    assert is_windows() is True
    assert is_wsl() is False
    assert detect_runtime_mode() == "win-to-win"

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "name", "posix")
    assert is_windows() is False
    assert is_wsl() is True
    assert detect_runtime_mode() == "wsl-to-win"

    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.delenv("WSL_INTEROP", raising=False)
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    assert is_windows() is False
    assert is_wsl() is False
    assert detect_runtime_mode() == "other"


def test_windows_default_paths_and_temp_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows default path helpers ignore /mnt, /tmp, and TMPDIR, falling back TEMP -> TMP."""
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

    monkeypatch.setattr(paths_mod, "Path", _MockWindowsPath)
    monkeypatch.setattr(bridge_wire, "Path", _MockWindowsPath)
    monkeypatch.setattr(bridge_ux, "Path", _MockWindowsPath)
    monkeypatch.setenv("USERNAME", "alice")
    monkeypatch.setenv("USERPROFILE", r"C:\Users\alice")
    monkeypatch.setenv("LOCALAPPDATA", r"C:\Users\alice\AppData\Local")
    monkeypatch.setenv("TEMP", r"C:\Users\alice\AppData\Local\Temp")
    monkeypatch.setenv("TMP", r"C:\Users\alice\AppData\Local\TempFallback")

    assert detect_windows_user() == "alice"
    for p in (
        default_windows_temp_dir(),
        default_apps_dir(),
        default_handshake_path(),
        default_preview_dir(),
    ):
        assert "/mnt/" not in str(p) and not str(p).startswith("/tmp")
        assert PureWindowsPath(str(p)).drive == "C:"

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.delenv("TEMP", raising=False)
    monkeypatch.delenv("USERNAME", raising=False)
    assert str(default_apps_dir()) == r"C:\Users\alice\AppData\Local\OriginLab\Apps"
    assert str(default_windows_temp_dir()) == r"C:\Users\alice\AppData\Local\TempFallback"

    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", "D:/OriginTemp")
    monkeypatch.setenv("ORIGIN_MCP_APPS_DIR", "D:/OriginApps")
    monkeypatch.setenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", "D:/OriginTemp/custom/bridge.json")
    monkeypatch.setenv("ORIGIN_MCP_PREVIEW_DIR", "D:/OriginPreviews")
    assert str(default_handshake_path()) == r"D:\OriginTemp\custom\bridge.json"
    assert str(default_bridge_handshake_path()) == r"D:\OriginTemp\custom\bridge.json"
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    assert str(default_bridge_log_path()) == r"D:\OriginTemp\origin-mcp\bridge.log"

    # Real temp dirs: TMPDIR does not split handshake paths; invalid TEMP falls back to TMP.
    _clear_origin_env(monkeypatch)
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(paths_mod, "Path", Path)
    monkeypatch.setattr(bridge_wire, "Path", Path)
    monkeypatch.setattr(bridge_ux, "Path", Path)
    tmpdir_dir = tmp_path / "GitBashTmpDir"
    temp_dir = tmp_path / "WinTemp"
    tmp_dir = tmp_path / "WinTmpFallback"
    for d in (tmpdir_dir, temp_dir, tmp_dir):
        d.mkdir()
    monkeypatch.setenv("TMPDIR", str(tmpdir_dir))
    monkeypatch.setenv("TEMP", str(temp_dir))
    monkeypatch.setenv("TMP", str(tmp_dir))
    assert default_windows_temp_dir() == temp_dir
    assert default_bridge_handshake_path() == temp_dir / "origin-mcp" / "bridge.json"

    monkeypatch.setenv("TEMP", str(tmp_path / "DoesNotExistTemp"))
    assert default_windows_temp_dir() == tmp_dir
    assert default_bridge_handshake_path() == tmp_dir / "origin-mcp" / "bridge.json"


def test_windows_path_translation_and_edge_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Native Windows path translation never calls wslpath and handles UNC/reserved/drive-only."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "name", "nt")

    class _MockWinPath(PureWindowsPath):
        @classmethod
        def home(cls) -> _MockWinPath:
            return cls(r"C:\Users\fallback")

    monkeypatch.setattr(paths_mod, "Path", _MockWinPath)
    monkeypatch.setattr(
        os.path,
        "abspath",
        lambda p: ntpath.normpath(ntpath.join(r"C:\Work", str(p).replace("/", "\\"))),
    )

    assert wsl_to_windows_path(r"C:\Users\alice\data.csv") == r"C:\Users\alice\data.csv"
    assert to_origin_windows_path("C:/Users/alice/sub/../data.csv") == r"C:\Users\alice\data.csv"
    assert to_origin_windows_path("E:/数据/电输运.csv") == r"E:\数据\电输运.csv"
    assert to_origin_windows_path(r"\\fileserver\lab\dos\..\fe.csv") == r"\\fileserver\lab\fe.csv"
    assert to_origin_windows_path(r".\data.csv") == r"C:\Work\data.csv"
    assert (
        str(windows_to_wsl_path("C:/Users/alice/数据/电输运.csv"))
        == r"C:\Users\alice\数据\电输运.csv"
    )
    assert str(to_local_path(r".\outputs\fig1.png")) == r"C:\Work\outputs\fig1.png"

    with pytest.raises(OriginMCPError) as exc_info:
        wsl_to_windows_path("   ")
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR
    assert wsl_to_windows_path("  C:/Users/alice/a.csv  ") == r"C:\Users\alice\a.csv"
    assert wsl_to_windows_path("//fileserver/share/data.csv") == r"\\fileserver\share\data.csv"
    monkeypatch.setattr(
        os.path,
        "abspath",
        lambda p: ntpath.normpath(ntpath.join(r"C:\Work", str(p).lstrip("/").replace("/", "\\"))),
    )
    assert not wsl_to_windows_path("///foo/bar").startswith(r"\\")

    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.setenv("USERPROFILE", "C:\\")
    assert detect_windows_user() == "fallback"

    for raw_name in ("CON.csv", "nul.dat", "COM1.txt", "lpt9.csv", "AUX.extra.csv", "PRN.csv"):
        assert _safe_filename(raw_name) == f"staged_{raw_name}"

    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", "  C:  ")
    assert str(default_windows_temp_dir()) == "C:\\"
    assert str(default_handshake_path()) == r"C:\origin-mcp\bridge.json"


def test_windows_staging_readonly_and_lock_retry_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Stage Chinese & read-only files under %TEMP%; retry transient locks & clear read-only."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("time.sleep", lambda _s: None)

    win_temp = tmp_path / "WinTemp"
    win_temp.mkdir()
    monkeypatch.setenv("TEMP", str(win_temp))

    src = tmp_path / "数据" / "电输运.csv"
    src.parent.mkdir(parents=True)
    src.write_text("Energy,DOS\n-5.0,0.1\n0.0,2.5\n", encoding="utf-8")
    os.chmod(src, stat.S_IREAD)

    real_rmtree = shutil.rmtree
    attempts = {"count": 0}

    def _flaky_rmtree(path: Any, *args: Any, **kwargs: Any) -> None:
        if not kwargs.get("ignore_errors", False):
            attempts["count"] += 1
            if attempts["count"] <= 2:
                raise PermissionError(13, "WinError 32: file in use by Origin")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _flaky_rmtree)
    try:
        with stage_file_for_origin(src) as staged:
            staged_dir_seen = staged.staging_dir
            assert staged_dir_seen.parent == win_temp / "origin-mcp-staging"
            assert staged.staged_local_path.name == "staged_file.csv"
            assert bool(staged.staged_local_path.stat().st_mode & stat.S_IWRITE)
        assert attempts["count"] == 3
        assert not staged_dir_seen.exists()
    finally:
        os.chmod(src, stat.S_IREAD | stat.S_IWRITE)

    # Read-only nested file cleared on retry
    ro_dir = win_temp / "origin-mcp-staging" / "ro_case"
    ro_file = ro_dir / "nested" / "locked.csv"
    ro_file.parent.mkdir(parents=True)
    ro_file.write_text("a,b\n", encoding="utf-8")
    os.chmod(ro_file, stat.S_IREAD)
    ro_calls = {"n": 0}

    def _fail_until_writable(path: Any, *args: Any, **kwargs: Any) -> None:
        if not kwargs.get("ignore_errors", False):
            ro_calls["n"] += 1
            if not (ro_file.stat().st_mode & stat.S_IWRITE):
                raise PermissionError(13, "WinError 5: Access is denied")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _fail_until_writable)
    _cleanup_staging_dir(ro_dir)
    assert ro_calls["n"] == 2 and not ro_dir.exists()

    # Persistent PermissionError warns without masking tool return value
    def _always_locked(path: Any, *args: Any, **kwargs: Any) -> None:
        if not kwargs.get("ignore_errors", False):
            raise PermissionError(13, "locked")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", _always_locked)
    with caplog.at_level(logging.WARNING), stage_output_dir() as out_dir:
        (out_dir.local_path / "preview.png").write_bytes(b"fake")
    assert any("remained locked" in rec.message for rec in caplog.records)


def test_windows_install_bridge_replace_and_atomic_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Native Windows install-bridge --replace, os.replace retries, and error wrapping."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("time.sleep", lambda _s: None)

    local_appdata = tmp_path / "LocalAppData"
    apps_dir = local_appdata / "OriginLab" / "Apps"
    apps_dir.mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    (apps_dir / START_APP_NAME).mkdir()
    (apps_dir / f"{START_APP_NAME}.opx").write_bytes(b"legacy")

    custom_hs = "C:/Users/alice/AppData/Local/Temp/origin-mcp/bridge.json"
    rc = cli_main(["install-bridge", "--replace", "--port", "47688", "--handshake", custom_hs])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["runtime_mode"] == "win-to-win"
    assert not (apps_dir / START_APP_NAME).exists()
    toggle_py = (apps_dir / APP_NAME / "toggle_bridge.py").read_text(encoding="utf-8")
    assert r"C:\\Users\\alice\\AppData\\Local\\Temp\\origin-mcp\\bridge.json" in toggle_py
    assert "/mnt/c/" not in toggle_py
    raw_opx = (apps_dir / "OPXList.xml").read_bytes()
    assert b"\n" not in raw_opx.replace(b"\r\n", b"")
    assert {
        p.attrib["Label"] for p in ET.parse(apps_dir / "OPXList.xml").getroot().findall("Package")
    } == {APP_NAME}

    # Transient PermissionError retries on os.replace
    real_replace = os.replace
    replace_calls = {"n": 0}

    def _flaky_replace(src: Any, dst: Any) -> None:
        replace_calls["n"] += 1
        if replace_calls["n"] in (1, 2, 4):
            raise PermissionError(13, "WinError 32: AV lock")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_replace)
    write_handshake_atomic(tmp_path / "wire.json", {"ok": True})
    write_protocol_handshake_atomic(
        tmp_path / "proto.json",
        HandshakeInfo(port=47631, token="a" * 64, pid=1234, started_at="2026-12-29T00:00:00Z"),
    )
    assert replace_calls["n"] == 5
    monkeypatch.setattr(os, "replace", real_replace)

    # Persistent PermissionError on install-bridge --replace wraps cleanly
    monkeypatch.setattr(
        shutil,
        "rmtree",
        lambda *a, **kw: (_ for _ in ()).throw(PermissionError(13, "held open")),
    )
    with pytest.raises(OriginMCPError) as exc_info:
        install_bridge_apps(apps_dir, replace=True)
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR
    rc_err = cli_main(["install-bridge", "--apps-dir", str(apps_dir), "--replace"])
    assert rc_err == 1
    assert json.loads(capsys.readouterr().err)["error"]["code"] == "PATH_STAGING_ERROR"


def test_windows_short_path_doctor_and_winsock_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """GetShortPathNameW fallback, doctor ASCII-safe check & UTF-8 stdio, and WSAENETRESET."""
    _clear_origin_env(monkeypatch)
    _forbid_wslpath(monkeypatch)
    monkeypatch.setattr(sys, "platform", "win32")
    _configure_stdio_utf8()

    short_result = r"C:\Users\ZHANGS~1\AppData\Local\Temp\origin-mcp-staging\abc\staged_file.csv"

    class _ShortNameFn:
        def __init__(self, target: str) -> None:
            self._target = target
            self.argtypes: Any = None
            self.restype: Any = None

        def __call__(self, _long_path: str, buf: Any, buf_len: int) -> int:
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
    assert _to_windows_short_path(non_ascii_win, kernel32=_FakeKernel32(short_result)) == (
        short_result
    )
    assert _to_windows_short_path(non_ascii_win, kernel32=_FakeKernel32("")) == non_ascii_win

    ascii_temp = tmp_path / "AsciiTemp"
    ascii_temp.mkdir()
    monkeypatch.setenv("TEMP", str(ascii_temp))
    assert cli_main(["doctor"]) == 1
    doc_ascii = json.loads(capsys.readouterr().out)
    assert doc_ascii["runtime_mode"] == "win-to-win"
    assert doc_ascii["windows_temp_ascii_safe"] is True
    assert "/mnt/c" not in json.dumps(doc_ascii)

    zh_temp = tmp_path / "张三Temp"
    zh_temp.mkdir()
    monkeypatch.setenv("TEMP", str(zh_temp))
    cli_main(["doctor"])
    doc_zh = json.loads(capsys.readouterr().out)
    assert doc_zh["windows_temp_ascii_safe"] is False
    assert r"ORIGIN_MCP_TEMP_DIR=C:\OriginMCPTemp" in doc_zh["windows_temp_hint"]

    # Non-ConnectionError Winsock OSError maps cleanly to BRIDGE_UNREACHABLE
    hs_path = tmp_path / "bridge.json"
    protocol_mod.write_handshake_atomic(
        hs_path,
        HandshakeInfo(port=47631, token="b" * 64, pid=4321, started_at="2026-12-29T00:00:00Z"),
    )

    class _DummySocket:
        def __enter__(self) -> _DummySocket:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def settimeout(self, _t: float) -> None:
            return None

    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_kw: _DummySocket())
    monkeypatch.setattr(
        bridge_client_mod,
        "send_frame",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            OSError(10052, "WSAENETRESET: Network dropped connection on reset")
        ),
    )
    with pytest.raises(OriginMCPError) as exc_info:
        OriginBridgeClient(handshake_path=hs_path).heartbeat()
    assert exc_info.value.code == ErrorCode.BRIDGE_UNREACHABLE
    assert "WSAENETRESET" in exc_info.value.message
