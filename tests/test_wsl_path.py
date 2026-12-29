"""Unit tests for WSL <-> Windows path conversion, Chinese filename staging, and PNG dimensions."""

from __future__ import annotations

from pathlib import Path

import pytest

from origin_mcp.bridge.installer import _make_minimal_png
from origin_mcp.protocol import ErrorCode, OriginMCPError
from origin_mcp.wsl_path import (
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


def test_wsl_to_windows_and_back_pure_python() -> None:
    assert wsl_to_windows_path(
        "/mnt/c/Users/crack/AppData/Local/Temp/data.csv", use_wslpath=False
    ) == (r"C:\Users\crack\AppData\Local\Temp\data.csv")
    assert wsl_to_windows_path("/mnt/d/work/sub/file.dat", use_wslpath=False) == (
        r"D:\work\sub\file.dat"
    )
    assert wsl_to_windows_path(r"C:\Temp\already_win.csv", use_wslpath=False) == (
        r"C:\Temp\already_win.csv"
    )
    assert is_windows_path(r"C:\Temp\file.csv") is True
    assert is_windows_path(r"\\wsl.localhost\Ubuntu\home\a.csv") is True
    assert is_windows_path("/home/crack/file.csv") is False

    assert windows_to_wsl_path(r"C:\Users\crack\data.csv", use_wslpath=False) == Path(
        "/mnt/c/Users/crack/data.csv"
    )
    assert windows_to_wsl_path("D:/plots/fig1.png", use_wslpath=False) == Path(
        "/mnt/d/plots/fig1.png"
    )


def test_relative_mnt_path_and_temp_dir_env_windows_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """M7 regression: ORIGIN_MCP_TEMP_DIR converts Windows paths; relative /mnt/c resolves."""
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", r"C:\Users\crack\AppData\Local\Temp")
    assert default_windows_temp_dir() == Path("/mnt/c/Users/crack/AppData/Local/Temp")

    monkeypatch.setattr("os.path.abspath", lambda p: f"/mnt/c/work/{p}")
    assert wsl_to_windows_path("sub/data.csv", use_wslpath=False) == r"C:\work\sub\data.csv"


def test_safe_filename_preserves_extension_for_chinese_and_traversal() -> None:
    """H3 + H11 regression: pure Chinese filenames keep .csv/.dat; traversal stripped."""
    assert _safe_filename("电输运.csv") == "staged_file.csv"
    assert _safe_filename("测试.dat") == "staged_file.dat"
    assert _safe_filename("Fe DOS (0V).csv") == "Fe_DOS_0V.csv"
    assert _safe_filename("../../etc/passwd.png") == "passwd.png"
    assert _safe_filename(r"..\escape\Graph1.png") == "Graph1.png"


def test_wsl_to_windows_rejects_unconvertible_posix_without_wslpath() -> None:
    with pytest.raises(OriginMCPError) as exc_info:
        wsl_to_windows_path("/home/alice/data.csv", use_wslpath=False)
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR


def test_detect_windows_user_excludes_system_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ORIGIN_MCP_WIN_USER", raising=False)
    monkeypatch.setenv("USER", "linuxonly")
    (tmp_path / "Public" / "AppData" / "Local").mkdir(parents=True)
    (tmp_path / "Default" / "AppData" / "Local").mkdir(parents=True)
    (tmp_path / "researcher" / "AppData" / "Local").mkdir(parents=True)

    assert detect_windows_user(users_root=tmp_path) == "researcher"

    monkeypatch.setenv("USER", "seconduser")
    (tmp_path / "seconduser" / "AppData" / "Local").mkdir(parents=True)
    assert detect_windows_user(users_root=tmp_path) == "seconduser"


def test_stage_file_for_origin_chinese_filename_and_cleanup(tmp_path: Path) -> None:
    src = tmp_path / "input" / "电输运.csv"
    src.parent.mkdir(parents=True)
    src.write_text("Energy,DOS\n-5.0,0.1\n0.0,2.5\n5.0,0.2\n", encoding="utf-8")

    staging_root = tmp_path / "staging"
    staged_dir_seen: Path | None = None

    with stage_file_for_origin(src, staging_root=staging_root) as staged:
        staged_dir_seen = staged.staging_dir
        assert staged.staged_wsl_path.is_file()
        assert staged.staged_wsl_path.name == "staged_file.csv"
        assert staged.staged_wsl_path.suffix == ".csv"
        assert staged.staged_wsl_path.read_text(encoding="utf-8") == src.read_text(encoding="utf-8")

    assert staged_dir_seen is not None
    assert not staged_dir_seen.exists()


def test_stage_file_cleans_up_even_when_body_raises(tmp_path: Path) -> None:
    src = tmp_path / "data.csv"
    src.write_text("x,y\n1,2\n", encoding="utf-8")
    staging_root = tmp_path / "staging"
    captured_dir: Path | None = None

    with (
        pytest.raises(RuntimeError, match="boom"),
        stage_file_for_origin(src, staging_root=staging_root) as staged,
    ):
        captured_dir = staged.staging_dir
        assert captured_dir.is_dir()
        raise RuntimeError("boom")

    assert captured_dir is not None
    assert not captured_dir.exists()


def test_stage_file_missing_source_raises_path_staging_error(tmp_path: Path) -> None:
    with (
        pytest.raises(OriginMCPError) as exc_info,
        stage_file_for_origin(tmp_path / "missing.csv", staging_root=tmp_path / "s"),
    ):
        pass
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR


def test_stage_output_dir_cleans_up_and_strips_trailing_backslash(tmp_path: Path) -> None:
    staging_root = tmp_path / "out_staging"
    seen: Path | None = None
    with stage_output_dir(staging_root=staging_root) as out_dir:
        seen = out_dir.wsl_path
        assert seen.is_dir()
        assert not out_dir.windows_path.endswith("\\")
        (seen / "dummy.png").write_bytes(b"123")
    assert seen is not None
    assert not seen.exists()


def test_read_png_dimensions(tmp_path: Path) -> None:
    png_path = tmp_path / "sample.png"
    png_path.write_bytes(_make_minimal_png(123, 45, (10, 20, 30)))
    assert read_png_dimensions(png_path) == (123, 45)

    bad_path = tmp_path / "not_a_png.png"
    bad_path.write_bytes(b"not-a-png-file-at-all-1234567890")
    with pytest.raises(OriginMCPError) as exc_info:
        read_png_dimensions(bad_path)
    assert exc_info.value.code == ErrorCode.PATH_STAGING_ERROR
