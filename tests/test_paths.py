"""Unit tests for WSL <-> Windows path conversion, Chinese filename staging, and PNG dimensions."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from origin_mcp.bridge.installer import _make_minimal_png
from origin_mcp.paths import (
    _safe_filename,
    default_windows_temp_dir,
    detect_windows_user,
    is_windows_path,
    read_png_dimensions,
    stage_file_for_origin,
    stage_output_dir,
    windows_to_wsl_path,
    wsl_to_windows_path,
)
from origin_mcp.protocol import ErrorCode, OriginMCPError


def test_wsl_path_translation_user_detection_and_safe_filename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (
        wsl_to_windows_path("/mnt/c/Users/alice/AppData/Local/Temp/data.csv", use_wslpath=False)
        == r"C:\Users\alice\AppData\Local\Temp\data.csv"
    )
    assert wsl_to_windows_path("/mnt/d/work/sub/file.dat", use_wslpath=False) == (
        r"D:\work\sub\file.dat"
    )
    assert wsl_to_windows_path(r"C:\Temp\already_win.csv", use_wslpath=False) == (
        r"C:\Temp\already_win.csv"
    )
    assert is_windows_path(r"C:\Temp\file.csv") is True
    assert is_windows_path(r"\\wsl.localhost\Ubuntu\home\a.csv") is True
    assert is_windows_path("/home/alice/file.csv") is False
    assert windows_to_wsl_path(r"C:\Users\alice\data.csv", use_wslpath=False) == Path(
        "/mnt/c/Users/alice/data.csv"
    )
    assert windows_to_wsl_path("D:/plots/fig1.png", use_wslpath=False) == Path(
        "/mnt/d/plots/fig1.png"
    )

    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", r"C:\Users\alice\AppData\Local\Temp")
    assert default_windows_temp_dir() == Path("/mnt/c/Users/alice/AppData/Local/Temp")

    with monkeypatch.context() as mp:
        mp.setattr("os.path.abspath", lambda p: f"/mnt/c/work/{p}")
        assert wsl_to_windows_path("sub/data.csv", use_wslpath=False) == r"C:\work\sub\data.csv"

    with pytest.raises(OriginMCPError) as exc_info:
        wsl_to_windows_path("/home/alice/data.csv", use_wslpath=False)
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR

    assert _safe_filename("电输运.csv") == "staged_file.csv"
    assert _safe_filename("测试.dat") == "staged_file.dat"
    assert _safe_filename("Fe DOS (0V).csv") == "Fe_DOS_0V.csv"
    assert _safe_filename("../../etc/passwd.png") == "passwd.png"
    assert _safe_filename(r"..\escape\Graph1.png") == "Graph1.png"

    monkeypatch.delenv("ORIGIN_MCP_WIN_USER", raising=False)
    monkeypatch.setenv("USER", "linuxonly")
    (tmp_path / "Public" / "AppData" / "Local").mkdir(parents=True)
    (tmp_path / "Default" / "AppData" / "Local").mkdir(parents=True)
    (tmp_path / "researcher" / "AppData" / "Local").mkdir(parents=True)
    assert detect_windows_user(users_root=tmp_path) == "researcher"

    monkeypatch.setenv("USER", "seconduser")
    (tmp_path / "seconduser" / "AppData" / "Local").mkdir(parents=True)
    assert detect_windows_user(users_root=tmp_path) == "seconduser"


def test_staging_file_and_output_dir_cleanup_and_errors(tmp_path: Path) -> None:
    src = tmp_path / "input" / "电输运.csv"
    src.parent.mkdir(parents=True)
    src.write_text("Energy,DOS\n-5.0,0.1\n0.0,2.5\n5.0,0.2\n", encoding="utf-8")

    staging_root = tmp_path / "staging"
    staged_dir_seen: Path | None = None
    with stage_file_for_origin(src, staging_root=staging_root) as staged:
        staged_dir_seen = staged.staging_dir
        assert staged.staged_wsl_path.is_file()
        assert staged.staged_wsl_path.name == "staged_file.csv"
        assert staged.staged_wsl_path.read_text(encoding="utf-8") == src.read_text(encoding="utf-8")
    assert staged_dir_seen is not None and not staged_dir_seen.exists()

    captured_dir: Path | None = None
    with (
        pytest.raises(RuntimeError, match="boom"),
        stage_file_for_origin(src, staging_root=staging_root) as staged,
    ):
        captured_dir = staged.staging_dir
        assert captured_dir.is_dir()
        raise RuntimeError("boom")
    assert captured_dir is not None and not captured_dir.exists()

    with (
        pytest.raises(OriginMCPError) as exc_info,
        stage_file_for_origin(tmp_path / "missing.csv", staging_root=tmp_path / "s"),
    ):
        pass
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR

    out_seen: Path | None = None
    with stage_output_dir(staging_root=tmp_path / "out_staging") as out_dir:
        out_seen = out_dir.wsl_path
        assert out_seen.is_dir()
        assert not out_dir.windows_path.endswith("\\")
        (out_seen / "dummy.png").write_bytes(b"123")
    assert out_seen is not None and not out_seen.exists()


def test_read_png_dimensions(tmp_path: Path) -> None:
    png_path = tmp_path / "sample.png"
    png_path.write_bytes(_make_minimal_png(123, 45, (10, 20, 30)))
    assert read_png_dimensions(png_path) == (123, 45)

    bad_path = tmp_path / "not_a_png.png"
    bad_path.write_bytes(b"not-a-png-file-at-all-1234567890")
    with pytest.raises(OriginMCPError) as exc_info:
        read_png_dimensions(bad_path)
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR


def test_origin_profile_apps_resolution_ignores_installer_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    from origin_mcp import paths as paths_mod

    monkeypatch.setenv("ORIGIN_MCP_APPS_DIR", str(tmp_path / "Wrong Apps"))
    monkeypatch.setenv("ORIGIN_MCP_WIN_USER", "not-the-Windows-user")
    monkeypatch.setattr(paths_mod, "is_windows", lambda: False)
    monkeypatch.setattr(paths_mod, "is_wsl", lambda: True)

    def known_folder(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert args[0][0] == "powershell.exe"
        assert kwargs["encoding"] == "utf-8"
        return subprocess.CompletedProcess(
            args[0], 0, stdout="D:\\科研 User\\Local AppData\r\n", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", known_folder)
    assert paths_mod.origin_profile_apps_dir() == (
        Path("/mnt/d/科研 User/Local AppData/OriginLab/Apps")
    )
    assert paths_mod.default_apps_dir() == tmp_path / "Wrong Apps"

    def unavailable(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("powershell.exe unavailable")

    monkeypatch.setattr(subprocess, "run", unavailable)
    with pytest.raises(OriginMCPError, match="Cannot verify"):
        paths_mod.origin_profile_apps_dir()
