"""Comprehensive offline tests for multi-instance (multi-Origin) discovery, routing, and UX."""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from origin_mcp import bridge_client as bridge_client_mod
from origin_mcp.bridge import server as bridge_server_mod
from origin_mcp.bridge.dispatcher import ThreadPumpDispatcher
from origin_mcp.bridge.installer import APP_NAME, install_bridge_apps
from origin_mcp.bridge.server import (
    OriginBridgeServer,
    get_active_bridge,
    start_bridge,
    stop_bridge,
)
from origin_mcp.bridge.ux import BridgeStatusIndicator, FloatingStatusPill
from origin_mcp.bridge.wire import (
    BRIDGE_VERSION,
    PROTOCOL_VERSION,
    validate_bridge_port,
    write_handshake_atomic,
)
from origin_mcp.bridge_client import (
    OriginBridgeClient,
    _safe_unlink_if_unchanged,
)
from origin_mcp.cli import build_parser
from origin_mcp.cli import main as cli_main
from origin_mcp.protocol import BridgeResponse, ErrorCode, HandshakeInfo, OriginMCPError
from origin_mcp.server import create_server
from origin_mcp.tools import implementations as impl
from origin_mcp.tools.models import LabelSpec
from test_floating_pill import _FakePillWin32Env
from test_tools_mock_bridge import (
    StrictMockOriginRuntime,
    _call_mcp_tool,
    _install_mock_staging_path_map,
)


class _ProjectMockRuntime(StrictMockOriginRuntime):
    """StrictMockOriginRuntime with configurable live ``project_path`` for multi-Origin tests."""

    def __init__(self, project_path: str, *, active_window: str = "Graph1") -> None:
        super().__init__()
        self.project_path = project_path
        self.active_window = active_window

    def get_status(self) -> dict[str, Any]:
        return {
            "origin_version": "10.40",
            "project_path": self.project_path,
            "active_window": self.active_window,
            "active_folder": self.active_folder,
            "visible": True,
        }


def _start_mock_instance(
    instances_dir: Path,
    *,
    pid: int,
    project_path: str,
    handshake_path: Path | None = None,
    runtime: _ProjectMockRuntime | None = None,
    automatic: bool = False,
) -> tuple[OriginBridgeServer, _ProjectMockRuntime, ThreadPumpDispatcher]:
    rt = runtime if runtime is not None else _ProjectMockRuntime(project_path)
    disp = ThreadPumpDispatcher(tick_interval_s=0.01)
    hs_path = handshake_path if handshake_path is not None else instances_dir / f"bridge-{pid}.json"
    srv = OriginBridgeServer(
        runtime=rt,
        dispatcher=disp,
        port=0,
        pid=pid,
        handshake_path=hs_path,
        automatic=automatic,
    )
    srv.start()
    return srv, rt, disp


# ---------------------------------------------------------------------------
# 1. Per-PID registry, Windows SO_EXCLUSIVEADDRUSE, and tray removal
# ---------------------------------------------------------------------------


def test_per_pid_registry_isolation_and_pinned_env_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default mode writes instances/bridge-<pid>.json; ORIGIN_MCP_BRIDGE_HANDSHAKE pins 1 file."""
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path))
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)

    s1 = OriginBridgeServer(
        runtime=_ProjectMockRuntime(r"D:\exp\A.opju"),
        dispatcher=ThreadPumpDispatcher(tick_interval_s=0.01),
        port=0,
        pid=10101,
    )
    s2 = OriginBridgeServer(
        runtime=_ProjectMockRuntime(r"D:\exp\B.opju"),
        dispatcher=ThreadPumpDispatcher(tick_interval_s=0.01),
        port=0,
        pid=20202,
    )
    try:
        info1 = s1.start()
        info2 = s2.start()

        inst_dir = tmp_path / "origin-mcp" / "instances"
        hs1 = inst_dir / "bridge-10101.json"
        hs2 = inst_dir / "bridge-20202.json"
        legacy = tmp_path / "origin-mcp" / "bridge.json"

        assert hs1.is_file()
        assert hs2.is_file()
        assert not legacy.exists()
        assert info1["bridge_version"] == BRIDGE_VERSION == "0.7.0"
        assert info1["instance_id"] == "pid:10101"
        assert info1["initial_project_path"] == r"D:\exp\A.opju"
        assert info2["port"] != info1["port"]

        # Stopping s1 removes ONLY bridge-10101.json and leaves bridge-20202.json intact.
        s1.stop()
        assert not hs1.exists()
        assert hs2.is_file()

        # Pinned single-file override bypasses registry directory cleanly.
        pinned_file = tmp_path / "custom_pinned.json"
        monkeypatch.setenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", str(pinned_file))
        s3 = OriginBridgeServer(
            runtime=_ProjectMockRuntime(r"D:\exp\Pinned.opju"),
            dispatcher=ThreadPumpDispatcher(tick_interval_s=0.01),
            port=0,
            pid=30303,
        )
        try:
            s3.start()
            assert pinned_file.is_file()
            pinned_client = OriginBridgeClient()
            assert pinned_client.is_pinned_single_file is True
            st = impl.origin_status(pinned_client)
            assert st.pid == 30303
            assert st.project_name == "Pinned.opju"
        finally:
            s3.stop()
    finally:
        s1.stop()
        s2.stop()


def test_windows_socket_uses_exclusive_addr_use_never_reuseaddr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On win32, _bind_listener_socket sets SO_EXCLUSIVEADDRUSE (not SO_REUSEADDR) & falls back."""
    # Hold a real loopback port open so ephemeral port 0 can never collide with occupied_port.
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    holder.listen(1)
    occupied_port = int(holder.getsockname()[1])

    monkeypatch.setattr(sys, "platform", "win32")
    fake_exclusive_opt = 0xFFFFFFFB
    monkeypatch.setattr(socket, "SO_EXCLUSIVEADDRUSE", fake_exclusive_opt, raising=False)

    sock_opts: list[tuple[int, int, int]] = []
    real_setsockopt = socket.socket.setsockopt
    real_bind = socket.socket.bind
    bound_ports: list[int] = []

    def _spy_setsockopt(self_sock: socket.socket, level: int, optname: int, value: int) -> None:
        sock_opts.append((level, optname, value))
        if optname == fake_exclusive_opt:
            return
        real_setsockopt(self_sock, level, optname, value)

    def _spy_bind(self_sock: socket.socket, addr: Any) -> None:
        port = int(addr[1])
        bound_ports.append(port)
        real_bind(self_sock, addr)

    monkeypatch.setattr(socket.socket, "setsockopt", _spy_setsockopt)
    monkeypatch.setattr(socket.socket, "bind", _spy_bind)

    srv = OriginBridgeServer(
        runtime=_ProjectMockRuntime(r"D:\exp\B.opju"),
        dispatcher=ThreadPumpDispatcher(tick_interval_s=0.01),
        port=occupied_port,
        pid=2222,
        handshake_path=tmp_path / "bridge-2222.json",
    )
    try:
        info = srv.start()
        assert bound_ports == [occupied_port, 0]
        assert info["port"] != occupied_port and info["port"] > 0
        # Verify SO_REUSEADDR was NEVER set on win32, while SO_EXCLUSIVEADDRUSE WAS set.
        assert all(opt != socket.SO_REUSEADDR for _, opt, _ in sock_opts)
        assert any(opt == fake_exclusive_opt and val == 1 for _, opt, val in sock_opts)
    finally:
        srv.stop()
        holder.close()


# ---------------------------------------------------------------------------
# 2. Owner-close teardown (M1/L2)
# ---------------------------------------------------------------------------


def test_owner_close_and_wm_endsession_teardown_remove_own_handshake_only(
    tmp_path: Path,
) -> None:
    """Owner WM_DESTROY, !IsWindow(main_hwnd), and WM_ENDSESSION each remove own bridge file."""
    inst_dir = tmp_path / "instances"
    inst_dir.mkdir()
    other_hs = inst_dir / "bridge-9999.json"
    other_hs.write_text('{"pid": 9999}', encoding="utf-8")

    # 1. Owner-initiated WM_DESTROY on FloatingStatusPill tears down bridge & handshake
    env1 = _FakePillWin32Env()
    hs1 = inst_dir / "bridge-5001.json"

    class _Disp1(ThreadPumpDispatcher):
        main_hwnd = env1.main_hwnd

    ind1 = BridgeStatusIndicator(
        user32=env1.user32,
        gdi32=env1.gdi32,
        kernel32=env1.kernel32,
        require_win32=False,
        log_path=tmp_path / "bridge.log",
        instances_dir=inst_dir,
    )
    srv1 = OriginBridgeServer(
        runtime=_ProjectMockRuntime(r"D:\exp\one.opju"),
        dispatcher=_Disp1(tick_interval_s=0.01),
        port=0,
        pid=5001,
        handshake_path=hs1,
        status_indicator=ind1,
    )
    srv1.start()
    try:
        assert hs1.is_file()
        assert ind1.pill is not None and ind1.pill.hwnd is not None
        # Simulate Windows destroying owned pill (WM_DESTROY + WM_NCDESTROY) on owner exit
        pill_hwnd1 = ind1.pill.hwnd
        env1.send(pill_hwnd1, FloatingStatusPill.WM_DESTROY)
        env1.send(pill_hwnd1, FloatingStatusPill.WM_NCDESTROY)
        assert not srv1.is_running
        assert not hs1.exists()
        assert other_hs.is_file()
        # L2: UnregisterClassW ran even on owner-initiated destruction
        assert env1.registered_classes == {}
    finally:
        srv1.stop()

    # 2. _sync_with_owner detecting !IsWindow(main_hwnd) tears down bridge & handshake
    env2 = _FakePillWin32Env()
    hs2 = inst_dir / "bridge-5002.json"

    class _Disp2(ThreadPumpDispatcher):
        main_hwnd = env2.main_hwnd

    ind2 = BridgeStatusIndicator(
        user32=env2.user32,
        gdi32=env2.gdi32,
        kernel32=env2.kernel32,
        require_win32=False,
        log_path=tmp_path / "bridge.log",
        instances_dir=inst_dir,
    )
    srv2 = OriginBridgeServer(
        runtime=_ProjectMockRuntime(r"D:\exp\two.opju"),
        dispatcher=_Disp2(tick_interval_s=0.01),
        port=0,
        pid=5002,
        handshake_path=hs2,
        status_indicator=ind2,
    )
    srv2.start()
    try:
        assert hs2.is_file()
        assert ind2.pill is not None and ind2.pill.hwnd is not None
        env2.main_valid = False
        env2.send(ind2.pill.hwnd, FloatingStatusPill.WM_TIMER)
        assert not srv2.is_running
        assert not hs2.exists()
        assert other_hs.is_file()
    finally:
        srv2.stop()

    # 3. M1 regression: top-level WS_POPUP FloatingStatusPill handles real Windows WM_ENDSESSION
    env3 = _FakePillWin32Env()
    hs3 = inst_dir / "bridge-5003.json"

    class _Disp3(ThreadPumpDispatcher):
        main_hwnd = env3.main_hwnd

    ind3 = BridgeStatusIndicator(
        user32=env3.user32,
        gdi32=env3.gdi32,
        kernel32=env3.kernel32,
        require_win32=False,
        log_path=tmp_path / "bridge.log",
        instances_dir=inst_dir,
    )
    srv3 = OriginBridgeServer(
        runtime=_ProjectMockRuntime(r"D:\exp\three.opju"),
        dispatcher=_Disp3(tick_interval_s=0.01),
        port=0,
        pid=5003,
        handshake_path=hs3,
        status_indicator=ind3,
    )
    srv3.start()
    try:
        assert hs3.is_file()
        assert ind3.pill is not None and ind3.pill.hwnd is not None
        env3.send(ind3.pill.hwnd, FloatingStatusPill.WM_ENDSESSION, 1, 0)
        assert not srv3.is_running
        assert not hs3.exists()
        assert other_hs.is_file()
    finally:
        srv3.stop()


# ---------------------------------------------------------------------------
# 3. Stale pruning, mixed legacy/current discovery, live File->Open, UI block
# ---------------------------------------------------------------------------


def test_race_safe_stale_pruning_and_timeout_preservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify pruning on refused/auth/pid-mismatch/old-corrupt/old-tmp, NOT on timeout or race."""
    inst_dir = tmp_path / "instances"
    inst_dir.mkdir()
    legacy_hs = tmp_path / "bridge.json"

    # Start 1 live instance so we can also plant wrong-token and wrong-pid files pointing to it
    live_srv, _rt, _disp = _start_mock_instance(
        inst_dir,
        pid=4001,
        project_path=r"D:\work\live.opju",
    )

    # Acquire a guaranteed closed port for ECONNREFUSED
    tmp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tmp_sock.bind(("127.0.0.1", 0))
    dead_port = int(tmp_sock.getsockname()[1])
    tmp_sock.close()

    # 1. Dead ECONNREFUSED file -> should be pruned
    dead_hs = inst_dir / "bridge-4002.json"
    write_handshake_atomic(
        dead_hs,
        {
            "protocol_version": PROTOCOL_VERSION,
            "host": "127.0.0.1",
            "port": dead_port,
            "token": "d" * 64,
            "pid": 4002,
            "origin_version": "10.40",
            "started_at": "2026-12-29T00:00:00Z",
            "bridge_version": "0.2.0",
        },
    )

    # 2. Wrong token pointing at live port (AUTH_FAILED) -> should be pruned
    bad_auth_hs = inst_dir / "bridge-4003.json"
    write_handshake_atomic(
        bad_auth_hs,
        {
            "protocol_version": PROTOCOL_VERSION,
            "host": "127.0.0.1",
            "port": live_srv.port,
            "token": "0" * 64,
            "pid": 4003,
            "origin_version": "10.40",
            "started_at": "2026-12-29T00:00:00Z",
            "bridge_version": "0.2.0",
        },
    )

    # 3. Valid token on live port, but mismatched PID (port recycled) -> should be pruned
    wrong_pid_hs = inst_dir / "bridge-4004.json"
    write_handshake_atomic(
        wrong_pid_hs,
        {
            "protocol_version": PROTOCOL_VERSION,
            "host": "127.0.0.1",
            "port": live_srv.port,
            "token": live_srv.token,
            "pid": 4004,
            "origin_version": "10.40",
            "started_at": "2026-12-29T00:00:00Z",
            "bridge_version": "0.2.0",
        },
    )

    # 4. Old corrupt JSON + non-UTF-8 bytes (M2) (>1.0s) -> pruned; fresh corrupt preserved
    old_corrupt = inst_dir / "bridge-4005.json"
    old_corrupt.write_text("{truncated", encoding="utf-8")
    old_ts = time.time() - 5.0
    os.utime(old_corrupt, (old_ts, old_ts))

    old_bad_utf8 = inst_dir / "bridge-4009.json"
    old_bad_utf8.write_bytes(b"\xff\xfe\x00\x01corrupt")
    os.utime(old_bad_utf8, (old_ts, old_ts))

    fresh_corrupt = inst_dir / "bridge-4006.json"
    fresh_corrupt.write_text("{writing", encoding="utf-8")

    # 5. Orphaned .bridge-*.tmp (>60s) -> pruned; fresh .tmp -> preserved
    old_tmp = inst_dir / ".bridge-old.tmp"
    old_tmp.write_text("stale", encoding="utf-8")
    very_old = time.time() - 120.0
    os.utime(old_tmp, (very_old, very_old))

    fresh_tmp = inst_dir / ".bridge-fresh.tmp"
    fresh_tmp.write_text("writing", encoding="utf-8")

    # 6. Transient TimeoutError candidate -> MUST NOT be pruned!
    timeout_hs = inst_dir / "bridge-4007.json"
    write_handshake_atomic(
        timeout_hs,
        {
            "protocol_version": PROTOCOL_VERSION,
            "host": "127.0.0.1",
            "port": 49999,
            "token": "e" * 64,
            "pid": 4007,
            "origin_version": "10.40",
            "started_at": "2026-12-29T00:00:00Z",
            "bridge_version": "0.2.0",
        },
    )

    client = OriginBridgeClient(
        instances_dir=inst_dir,
        legacy_handshake_path=legacy_hs,
        discovery_timeout_s=0.5,
    )
    real_raw_rpc = client._raw_rpc

    def _timeout_for_4007(handshake: HandshakeInfo, *args: Any, **kwargs: Any) -> Any:
        if handshake.pid == 4007:
            raise TimeoutError("simulated transient host stall")
        return real_raw_rpc(handshake, *args, **kwargs)

    monkeypatch.setattr(client, "_raw_rpc", _timeout_for_4007)

    try:
        report = client.discover_instances(include_status=True, prune_stale=True)
        assert [i.pid for i in report.instances] == [4001]
        assert not dead_hs.exists()
        assert not bad_auth_hs.exists()
        assert not wrong_pid_hs.exists()
        assert not old_corrupt.exists()
        assert not old_bad_utf8.exists()
        assert not old_tmp.exists()
        # Preserved files
        assert fresh_corrupt.is_file()
        assert fresh_tmp.is_file()
        assert timeout_hs.is_file()
        assert timeout_hs in report.unreachable_files
        assert len(report.pruned_files) == 5

        # 7. Race-safety guard: _safe_unlink_if_unchanged refuses if file changed after snapshot
        race_file = inst_dir / "bridge-4008.json"
        race_file.write_text('{"pid": 4008}', encoding="utf-8")
        snap = race_file.stat()
        race_file.write_text('{"pid": 4008, "replaced": true}', encoding="utf-8")
        assert (
            _safe_unlink_if_unchanged(
                race_file,
                expected_mtime_ns=snap.st_mtime_ns,
                expected_size=snap.st_size,
            )
            is False
        )
        assert race_file.is_file()
    finally:
        live_srv.stop()


def test_mixed_version_discovery_live_open_and_modal_isolation(
    tmp_path: Path,
) -> None:
    """Mixed legacy/current discovery, dedup, live File->Open, and modal-blocked isolation."""
    inst_dir = tmp_path / "instances"
    inst_dir.mkdir()
    legacy_hs = tmp_path / "bridge.json"

    srv_legacy, rt_legacy, disp_legacy = _start_mock_instance(
        inst_dir,
        pid=6001,
        project_path=r"C:\old\legacy.opju",
        handshake_path=legacy_hs,
    )
    legacy_data = json.loads(legacy_hs.read_text(encoding="utf-8"))
    legacy_data["bridge_version"] = "0.1.0"
    legacy_data["future_extra_field"] = "ignored_cleanly"
    legacy_data.pop("instance_id", None)
    legacy_data.pop("initial_project_path", None)
    write_handshake_atomic(legacy_hs, legacy_data)

    srv_new, _rt2, _d2 = _start_mock_instance(
        inst_dir,
        pid=6002,
        project_path=r"C:\new\modern.opju",
    )

    try:
        client = OriginBridgeClient(instances_dir=inst_dir, legacy_handshake_path=legacy_hs)
        st = impl.origin_status(client)
        assert st.connected is True
        assert st.instance_count == 2
        assert st.selection_required is True
        by_pid = {item.pid: item for item in st.instances}
        assert by_pid[6001].project_name == "legacy.opju"
        assert by_pid[6002].project_name == "modern.opju"

        # Deduplication: identical (pid, port, token) in both locations returns once
        dup_copy = inst_dir / "bridge-6001.json"
        dup_copy.write_text(legacy_hs.read_text(encoding="utf-8"), encoding="utf-8")
        assert impl.origin_status(client).instance_count == 2

        # Live File -> Open updates project_path without restarting bridge
        rt_legacy.project_path = r"D:\work\renamed_live.opju"
        assert impl.origin_status(client, target="renamed_live.opju").pid == 6001

        # Modal-blocked Origin A does not stall discovery or calls to Origin B
        disp_legacy.pause(modal_dialog_title="Save Changes?")
        t0 = time.monotonic()
        st_all = impl.origin_status(client, timeout_s=1.0)
        assert time.monotonic() - t0 < 0.8
        by_pid = {item.pid: item for item in st_all.instances}
        assert by_pid[6001].ui_blocked is True
        assert by_pid[6001].modal_dialog_title == "Save Changes?"
        assert by_pid[6001].project_name == "renamed_live.opju"
        assert by_pid[6002].ui_blocked is False

        # L3 regression: select=True on modal-blocked instance does NOT mutate sticky selection!
        with pytest.raises(OriginMCPError) as blk_exc:
            impl.origin_status(client, target="renamed_live.opju", select=True)
        assert blk_exc.value.code == ErrorCode.ORIGIN_UI_BLOCKED
        assert client.selected_target is None

        with pytest.raises(OriginMCPError) as uncertain:
            impl.origin_list_project(client, target="modern.opju")
        assert uncertain.value.code == ErrorCode.AMBIGUOUS_ORIGIN_TARGET
        assert len(impl.origin_list_project(client, target="pid:6002").graphs) == 1
    finally:
        disp_legacy.resume()
        srv_legacy.stop()
        srv_new.stop()


# ---------------------------------------------------------------------------
# 4. Target matching, duplicate-filename guard, sticky selection & stop rules
# ---------------------------------------------------------------------------


def test_target_matching_precedence_and_duplicate_filename_disambiguation(
    tmp_path: Path,
) -> None:
    """Verify pid/port/full-path/WSL-path/name/stem/suffix & duplicate filename refusal."""
    inst_dir = tmp_path / "instances"
    inst_dir.mkdir()
    legacy_hs = tmp_path / "bridge.json"

    srv1, _rt1, _d1 = _start_mock_instance(
        inst_dir,
        pid=8101,
        project_path=r"D:\exp1\test.opju",
    )
    srv2, _rt2, _d2 = _start_mock_instance(
        inst_dir,
        pid=8102,
        project_path=r"D:\exp2\test.opju",
    )
    srv3, _rt3, _d3 = _start_mock_instance(
        inst_dir,
        pid=8103,
        project_path=r"E:\data\电输运.opju",
    )
    srv4, _rt4, _d4 = _start_mock_instance(
        inst_dir,
        pid=8104,
        project_path=r"D:\exp\exact.opju",
    )
    srv5, _rt5, _d5 = _start_mock_instance(
        inst_dir,
        pid=8105,
        project_path=r"D:\exp\exact.opj",
    )

    try:
        client = OriginBridgeClient(instances_dir=inst_dir, legacy_handshake_path=legacy_hs)

        # Duplicate filename & stem MUST refuse with AMBIGUOUS_ORIGIN_TARGET
        for dup_sel in ("test.opju", "test", "TEST.OPJU"):
            with pytest.raises(OriginMCPError) as exc_info:
                impl.origin_list_project(client, target=dup_sel)
            assert exc_info.value.code == ErrorCode.AMBIGUOUS_ORIGIN_TARGET
            matched_paths = {m["project_path"] for m in exc_info.value.details["matched_instances"]}
            assert matched_paths == {r"D:\exp1\test.opju", r"D:\exp2\test.opju"}

        # L1 regression: explicit .opju extension never collides with .opj (bare stem is ambiguous)
        assert impl.origin_status(client, target="exact.opju").pid == 8104
        assert impl.origin_status(client, target="exact.opj").pid == 8105
        with pytest.raises(OriginMCPError) as stem_exc:
            impl.origin_status(client, target="exact")
        assert stem_exc.value.code == ErrorCode.AMBIGUOUS_ORIGIN_TARGET

        # Disambiguate by full Windows path, WSL path, unique suffix, PID, bare int, and port!
        assert impl.origin_status(client, target=r"D:\exp1\test.opju").pid == 8101
        assert impl.origin_status(client, target="/mnt/d/exp2/test.opju").pid == 8102
        assert impl.origin_status(client, target="/mnt/d/Exp2/Test.opju").pid == 8102
        assert impl.origin_status(client, target="/mnt/D/EXP2/TEST.OPJU").pid == 8102
        assert impl.origin_status(client, target="exp1/test.opju").pid == 8101
        assert impl.origin_status(client, target="exp2/test").pid == 8102
        assert impl.origin_status(client, target="pid:8101").pid == 8101
        assert impl.origin_status(client, target="8102").pid == 8102
        assert impl.origin_status(client, target=f"port:{srv3.port}").pid == 8103
        assert impl.origin_status(client, target="电输运.opju").pid == 8103
        assert impl.origin_status(client, target="电输运").pid == 8103

        # Non-existent target raises ORIGIN_TARGET_NOT_FOUND with available_instances
        for missing in ("nonexistent.opju", "/mnt/d/Other/Test.opju"):
            with pytest.raises(OriginMCPError) as nf_exc:
                impl.origin_list_project(client, target=missing)
            assert nf_exc.value.code == ErrorCode.ORIGIN_TARGET_NOT_FOUND
            assert len(nf_exc.value.details["available_instances"]) == 5
    finally:
        srv1.stop()
        srv2.stop()
        srv3.stop()
        srv4.stop()
        srv5.stop()


def test_accidental_mutation_guard_sticky_selection_and_zero_silent_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Strict AMBIGUOUS refusal, sticky select=True, one-off override, and exit refusal."""
    inst_dir = tmp_path / "origin-mcp" / "instances"
    inst_dir.mkdir(parents=True)
    legacy_hs = tmp_path / "origin-mcp" / "bridge.json"
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path))
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    staging_root = tmp_path / "staging"

    srv_a, rt_a, _da = _start_mock_instance(
        inst_dir,
        pid=9101,
        project_path=r"D:\manuscript\电输运.opju",
    )
    srv_b, rt_b, _db = _start_mock_instance(
        inst_dir,
        pid=9102,
        project_path=r"D:\scratch\test.opju",
    )

    csv_file = tmp_path / "input.csv"
    csv_file.write_text("X,Y\n1,2\n3,4\n", encoding="utf-8")

    try:
        client = OriginBridgeClient(instances_dir=inst_dir, legacy_handshake_path=legacy_hs)

        # 1. origin_status() succeeds without target, listing both instances
        st = impl.origin_status(client)
        assert st.connected is True
        assert st.instance_count == 2
        assert st.selection_required is True
        assert st.selected_target is None

        # 2. Mutating/query tools REFUSE without target (and import fails BEFORE staging!)
        with pytest.raises(OriginMCPError) as exc_list:
            impl.origin_list_project(client)
        assert exc_list.value.code == ErrorCode.AMBIGUOUS_ORIGIN_TARGET

        with pytest.raises(OriginMCPError) as exc_imp:
            impl.origin_import_table(
                client,
                source_path=str(csv_file),
                staging_root=staging_root,
            )
        assert exc_imp.value.code == ErrorCode.AMBIGUOUS_ORIGIN_TARGET
        assert not staging_root.exists()

        with pytest.raises(OriginMCPError) as exc_lt:
            impl.origin_run_labtalk(client, script='type "hi";')
        assert exc_lt.value.code == ErrorCode.AMBIGUOUS_ORIGIN_TARGET

        assert rt_a.executed_scripts == []
        assert rt_b.executed_scripts == []

        # 3. Pin sticky session target to 电输运.opju
        mcp = create_server(client=client)
        sel = _call_mcp_tool(mcp, "origin_status", {"target": "电输运.opju", "select": True})[
            "data"
        ]
        assert sel["selected_target"] == "pid:9101"
        assert sel["selected_project_path"] == rt_a.project_path
        assert any(i["pid"] == 9101 and i["is_selected"] for i in sel["instances"])

        # Omitted-target calls now route ONLY to Origin A
        impl.origin_run_labtalk(client, script='type "only_a";')
        assert len(rt_a.executed_scripts) == 1
        assert len(rt_b.executed_scripts) == 0

        # Explicit target="test.opju" overrides for THIS call only (sticky stays pid:9101)
        impl.origin_run_labtalk(client, script='type "once_b";', target="test.opju")
        assert len(rt_b.executed_scripts) == 1
        assert client.selected_target == "pid:9101"

        original_path = rt_a.project_path
        rt_a.project_path = r"D:\manuscript\Replacement.opju"
        raw_rpc = OriginBridgeClient._raw_rpc

        def time_out(
            bridge: OriginBridgeClient, hs: HandshakeInfo, method: str, *args: Any, **kwargs: Any
        ) -> BridgeResponse:
            if hs.pid == 9101 and method == fail_method:
                raise TimeoutError(f"fixture {method} timeout")
            return raw_rpc(bridge, hs, method, *args, **kwargs)

        fail_method = "status"
        with monkeypatch.context() as failing:
            failing.setattr(OriginBridgeClient, "_raw_rpc", time_out)
            for selector in (original_path, "电输运.opju", "manuscript/电输运"):
                with pytest.raises(OriginMCPError) as error:
                    impl.origin_run_labtalk(client, script='type "blocked";', target=selector)
                assert error.value.code == ErrorCode.TIMEOUT
            assert cli_main(["doctor", "--target", original_path]) == 1
            assert json.loads(capsys.readouterr().out)["error"]["code"] == ErrorCode.TIMEOUT
            fail_method = "heartbeat"
            assert cli_main(["doctor", "--target", "pid:9101"]) == 1
            assert json.loads(capsys.readouterr().out)["error"]["code"] == ErrorCode.TIMEOUT
            assert cli_main(["doctor"]) == 1
            assert json.loads(capsys.readouterr().out)["selected_instance"] is None
            for _ in range(2):
                with pytest.raises(OriginMCPError) as error:
                    impl.origin_run_labtalk(client, script='type "blocked";')
                assert error.value.code == ErrorCode.TIMEOUT
                assert client.selected_target == "pid:9101"

        # A change after successful status, but before execution, is refused on the UI thread.
        rt_a.project_path = original_path
        bound = client.for_target(original_path)
        rt_a.project_path = r"D:\manuscript\Replacement.opju"
        with pytest.raises(OriginMCPError, match="no longer open"):
            bound.run_labtalk('type "blocked";')
        assert len(rt_a.executed_scripts) == len(rt_b.executed_scripts) == 1

        rejected = _call_mcp_tool(mcp, "origin_run_labtalk", {"script": 'type "blocked";'})
        assert rejected["error"]["code"] == ErrorCode.ORIGIN_TARGET_NOT_FOUND
        with pytest.raises(OriginMCPError) as write_blocked:
            client.for_target().write_worksheet(
                book_name="Book1",
                columns=[{"designation": "X", "data": [1.0]}],
            )
        assert write_blocked.value.code == ErrorCode.ORIGIN_TARGET_NOT_FOUND
        assert (
            _call_mcp_tool(mcp, "origin_status", {})["error"]["code"]
            == ErrorCode.ORIGIN_TARGET_NOT_FOUND
        )
        assert len(rt_a.executed_scripts) == len(rt_b.executed_scripts) == 1
        rt_a.project_path = original_path
        assert _call_mcp_tool(mcp, "origin_run_labtalk", {"script": 'type "restored";'})["ok"]
        pid_selection = _call_mcp_tool(mcp, "origin_status", {"target": "pid:9101", "select": True})
        assert pid_selection["data"]["selected_project_path"] is None
        rt_a.project_path = r"D:\manuscript\Replacement.opju"
        assert _call_mcp_tool(mcp, "origin_run_labtalk", {"script": 'type "instance";'})["ok"]

        # Closing the sticky target must never silently route a write elsewhere.
        srv_a.stop()
        with pytest.raises(OriginMCPError) as stale_exc:
            impl.origin_run_labtalk(client, script='type "must_not_hit_b";')
        assert stale_exc.value.code == ErrorCode.ORIGIN_TARGET_NOT_FOUND
        assert client.selected_target == "pid:9101"
        assert srv_b.is_running
        assert len(rt_b.executed_scripts) == 1
        impl.origin_status(client, clear_selection=True)
        impl.origin_run_labtalk(client, script='type "after_clear";')
        assert len(rt_b.executed_scripts) == 2
    finally:
        srv_a.stop()
        srv_b.stop()


def test_project_selectors_require_status_from_all_eligible_instances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path))
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    registry = tmp_path / "origin-mcp" / "instances"
    a, runtime_a, _ = _start_mock_instance(registry, pid=9121, project_path=r"D:\a\Same.opju")
    b, runtime_b, _ = _start_mock_instance(registry, pid=9122, project_path=r"D:\b\Old.opju")
    dead_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    dead_sock.bind(("127.0.0.1", 0))
    dead_port = int(dead_sock.getsockname()[1])
    dead_sock.close()
    stale_hs = registry / "bridge-9199.json"
    stale_payload = {
        "host": "127.0.0.1",
        "port": dead_port,
        "token": "e" * 64,
        "pid": 9199,
        "origin_version": "10.40",
        "started_at": "2026-12-29T00:00:00Z",
        "bridge_version": BRIDGE_VERSION,
        "protocol_version": PROTOCOL_VERSION,
    }
    write_handshake_atomic(stale_hs, stale_payload)
    try:
        mcp = create_server(client=OriginBridgeClient())
        runtime_b.project_path = r"D:\b\Same.opju"
        normal_rpc = OriginBridgeClient._raw_rpc

        def timeout_b(
            client: OriginBridgeClient, hs: HandshakeInfo, method: str, *args: Any, **kwargs: Any
        ) -> BridgeResponse:
            if hs.pid == 9122 and method == "status":
                raise TimeoutError("fixture peer status timeout")
            return normal_rpc(client, hs, method, *args, **kwargs)

        with monkeypatch.context() as blocked:
            blocked.setattr(OriginBridgeClient, "_raw_rpc", timeout_b)
            for target in ("Same.opju", r"D:\a\Same.opju", "a/Same"):
                assert cli_main(["doctor", "--target", target]) == 1
                doctor = json.loads(capsys.readouterr().out)
                assert doctor["selected_instance"] is None
                peer = doctor["error"]["details"]["unresolved_instances"][0]
                assert peer["pid"] == 9122 and peer["status_error"]["code"] == ErrorCode.TIMEOUT
                for tool, args in (
                    ("origin_status", {}),
                    ("origin_run_labtalk", {"script": 'type "blocked";'}),
                ):
                    result = _call_mcp_tool(mcp, tool, {"target": target, **args})
                    assert result["error"]["code"] == ErrorCode.AMBIGUOUS_ORIGIN_TARGET
                    assert result["error"]["details"]["unresolved_instances"][0]["pid"] == 9122
            assert runtime_a.executed_scripts == runtime_b.executed_scripts == []
            for target in ("pid:9121", f"port:{a.port}"):
                assert _call_mcp_tool(
                    mcp,
                    "origin_run_labtalk",
                    {
                        "target": target,
                        "script": 'type "instance";',
                    },
                )["ok"]
        recovered = _call_mcp_tool(mcp, "origin_status", {"target": "Same.opju"})
        assert recovered["error"]["code"] == ErrorCode.AMBIGUOUS_ORIGIN_TARGET
        assert all(
            i["project_verified"] for i in recovered["error"]["details"]["matched_instances"]
        )
        # Verifiably exited stale process (pruned or unprunable connection_refused)
        # must never block a unique full-path or suffix match.
        write_handshake_atomic(stale_hs, stale_payload)
        assert cli_main(["doctor", "--target", r"D:\a\Same.opju"]) == 0
        doc_ok = json.loads(capsys.readouterr().out)
        assert doc_ok["selected_instance"]["pid"] == 9121
        assert doc_ok["pruned_stale_details"][0]["reason"] == "connection_refused"
        write_handshake_atomic(stale_hs, stale_payload)
        client_noprune = OriginBridgeClient()
        no_prune_report = client_noprune.discover_instances(include_status=True, prune_stale=False)
        assert client_noprune.resolve_target(no_prune_report, r"D:\a\Same.opju").pid == 9121
        for target in (r"D:\a\Same.opju", "a/Same"):
            assert _call_mcp_tool(mcp, "origin_status", {"target": target})["data"]["pid"] == 9121
        # Fresh malformed and unreadable (PermissionError) peer handshakes must
        # block project selectors while explicit PID/port targets keep working.
        runtime_b.project_path = r"D:\b\Old.opju"
        malformed_hs = registry / "bridge-9123.json"
        malformed_hs.write_text('{"pid":', encoding="utf-8")
        try:
            for target in ("Same.opju", r"D:\a\Same.opju", "a/Same"):
                assert cli_main(["doctor", "--target", target]) == 1
                doc_bad = json.loads(capsys.readouterr().out)
                assert doc_bad["unreachable_details"][0]["reason"] == "malformed_response"
                peer = doc_bad["error"]["details"]["unresolved_instances"][0]
                assert peer["path"] == str(malformed_hs)
                assert peer["reason"] == "malformed_response"
                status_bad = _call_mcp_tool(mcp, "origin_status", {"target": target})
                assert status_bad["error"]["code"] == ErrorCode.AMBIGUOUS_ORIGIN_TARGET
                assert status_bad["error"]["details"]["unresolved_instances"][0]["path"] == str(
                    malformed_hs
                )
            assert _call_mcp_tool(mcp, "origin_status", {"target": "pid:9121"})["data"]["pid"] == (
                9121
            )
            assert (
                _call_mcp_tool(mcp, "origin_status", {"target": f"port:{a.port}"})["data"]["pid"]
                == 9121
            )
        finally:
            malformed_hs.unlink(missing_ok=True)

        unreadable_hs = registry / "bridge-9124.json"
        unreadable_hs.write_text("{}", encoding="utf-8")
        old_time = time.time() - 10.0
        os.utime(unreadable_hs, (old_time, old_time))
        real_read_text = Path.read_text

        def deny_peer(self_p: Path, *args: Any, **kwargs: Any) -> str:
            if self_p == unreadable_hs:
                raise PermissionError("fixture access denied")
            return real_read_text(self_p, *args, **kwargs)

        try:
            with monkeypatch.context() as denied:
                denied.setattr(Path, "read_text", deny_peer)
                for target in ("Same.opju", r"D:\a\Same.opju", "a/Same"):
                    assert cli_main(["doctor", "--target", target]) == 1
                    doc_deny = json.loads(capsys.readouterr().out)
                    assert doc_deny["unreachable_details"][0]["reason"] == "unreadable"
                    peer = doc_deny["error"]["details"]["unresolved_instances"][0]
                    assert peer["path"] == str(unreadable_hs)
                    assert peer["reason"] == "unreadable"
                    status_deny = _call_mcp_tool(mcp, "origin_status", {"target": target})
                    assert status_deny["error"]["code"] == ErrorCode.AMBIGUOUS_ORIGIN_TARGET
                    assert (
                        status_deny["error"]["details"]["unresolved_instances"][0]["reason"]
                        == "unreadable"
                    )
                assert unreadable_hs.exists()
                assert (
                    _call_mcp_tool(mcp, "origin_status", {"target": "pid:9121"})["data"]["pid"]
                    == 9121
                )
                assert (
                    _call_mcp_tool(mcp, "origin_status", {"target": f"port:{a.port}"})["data"][
                        "pid"
                    ]
                    == 9121
                )
        finally:
            unreadable_hs.unlink(missing_ok=True)
        assert len(runtime_a.executed_scripts) == 2 and runtime_b.executed_scripts == []
    finally:
        a.stop()
        b.stop()


# ---------------------------------------------------------------------------
# 5. Multi-round-trip pinning, FastMCP SDK dispatch & CLI status/doctor
# ---------------------------------------------------------------------------


def test_multi_round_trip_tools_pin_resolved_pid_across_concurrent_origin_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-round-trip tools stay pinned even if a 2nd Origin starts mid-call."""
    _install_mock_staging_path_map(monkeypatch, tmp_path)
    inst_dir = tmp_path / "instances"
    inst_dir.mkdir()
    legacy_hs = tmp_path / "bridge.json"
    staging_root = tmp_path / "staging"

    s2_holder: list[OriginBridgeServer] = []

    class _SpawningRuntime(_ProjectMockRuntime):
        def run_labtalk(
            self, script: str, *, capture_log: bool = True, read_only: bool = False
        ) -> dict[str, Any]:
            # After round-trip 1 finishes, spin up a 2nd Origin instance mid-call!
            if len(self.executed_scripts) == 1 and not s2_holder:
                s2, _, _ = _start_mock_instance(
                    inst_dir,
                    pid=9302,
                    project_path=r"D:\p\intruder.opju",
                )
                s2_holder.append(s2)
            return super().run_labtalk(script, capture_log=capture_log, read_only=read_only)

    rt1 = _SpawningRuntime(r"D:\p\primary.opju")
    s1, _, _ = _start_mock_instance(
        inst_dir,
        pid=9301,
        project_path=r"D:\p\primary.opju",
        runtime=rt1,
    )

    try:
        client = OriginBridgeClient(instances_dir=inst_dir, legacy_handshake_path=legacy_hs)
        # Starts with 1 instance (omitted target), spawns 2nd Origin during round-trip 2:
        # pinning guarantees all 4 round-trips complete cleanly on pid:9301!
        placed = impl.origin_place_labels(
            client,
            graph_name="Graph1",
            run_pfit2l_first=True,
            labels=[LabelSpec(layer_index=1, name="lblPin", text="Fe", x=0.0, dy_mm=4.0)],
        )
        assert placed.round_trips == 4
        assert len(s2_holder) == 1

        # Also verify origin_export_figure pins across its 2 round-trips with explicit target
        out_png = tmp_path / "pinned_export.png"
        exported = impl.origin_export_figure(
            client,
            graph_name="Graph1",
            output_path=str(out_png),
            dpi=150,
            staging_root=staging_root,
            target="primary.opju",
        )
        assert Path(exported.output_path).is_file()
    finally:
        s1.stop()
        for s in s2_holder:
            s.stop()


def test_cli_status_and_doctor_multi_instance_wsl_and_mocked_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Doctor and MCP resolve live saved and untitled projects with the same selection rules."""
    parser = build_parser()
    for subcmd in ("serve", "status", "doctor", "install-bridge"):
        assert parser.parse_args(["--handshake", "/tmp/custom.json", subcmd]).handshake == (
            "/tmp/custom.json"
        )
    assert parser.parse_args(["status", "--handshake", "/tmp/after.json"]).handshake == (
        "/tmp/after.json"
    )

    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path))

    inst_dir = tmp_path / "origin-mcp" / "instances"
    inst_dir.mkdir(parents=True)
    legacy_hs = tmp_path / "origin-mcp" / "bridge.json"

    s1, rt1, disp1 = _start_mock_instance(inst_dir, pid=9501, project_path=r"D:\exp\projA.opju")
    s2, _, _ = _start_mock_instance(inst_dir, pid=9502, project_path="", handshake_path=legacy_hs)

    # Plant 1 stale file that doctor should prune and report
    tmp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tmp_sock.bind(("127.0.0.1", 0))
    dead_port = int(tmp_sock.getsockname()[1])
    tmp_sock.close()
    stale_hs = inst_dir / "bridge-9599.json"
    write_handshake_atomic(
        stale_hs,
        {
            "protocol_version": PROTOCOL_VERSION,
            "host": "127.0.0.1",
            "port": dead_port,
            "token": "f" * 64,
            "pid": 9599,
            "origin_version": "10.40",
            "started_at": "2026-12-29T00:00:00Z",
            "bridge_version": "0.2.0",
        },
    )
    stale_snapshot = stale_hs.read_bytes()

    try:
        # 1. doctor (WSL/Linux mode) — L5 regression: discover_instances called exactly once!
        status_budgets: list[float] = []
        orig_disc = bridge_client_mod.OriginBridgeClient.discover_instances

        def _counting_disc(self_c: OriginBridgeClient, *args: Any, **kwargs: Any) -> Any:
            status_budgets.append(kwargs["status_timeout_s"])
            return orig_disc(self_c, *args, **kwargs)

        monkeypatch.setattr(
            bridge_client_mod.OriginBridgeClient,
            "discover_instances",
            _counting_disc,
        )
        assert cli_main(["doctor"]) == 1
        assert status_budgets == [4.0]
        doc = json.loads(capsys.readouterr().out)
        assert doc["healthy"] is False
        assert doc["version"] == doc["expected_bridge_version"] == BRIDGE_VERSION
        assert doc["instance_count"] == 2
        assert doc["pruned_stale_count"] == 1
        assert doc["pruned_stale_details"][0]["reason"] == "connection_refused"
        assert not stale_hs.exists()
        assert doc["selected_instance"] is None
        assert doc["error"]["code"] == ErrorCode.AMBIGUOUS_ORIGIN_TARGET
        assert "doctor --target pid:" in doc["selection_hint"]
        assert {item["pid"] for item in doc["instances"]} == {9501, 9502}
        stale_hs.write_bytes(stale_snapshot)
        assert cli_main(["doctor", "--target", "pid:9599"]) == 1
        refused = json.loads(capsys.readouterr().out)
        assert refused["error"]["details"]["reason"] == "connection_refused"
        assert refused["pruned_stale_details"][0]["pid"] == 9599
        stale_hs.write_bytes(stale_snapshot)
        with pytest.raises(OriginMCPError) as status_refused:
            impl.origin_status(OriginBridgeClient(), target="pid:9599")
        assert status_refused.value.to_dict() == refused["error"]
        stale_hs.write_bytes(stale_snapshot)
        status_all = impl.origin_status(OriginBridgeClient())
        assert status_all.pruned_stale_details[0]["reason"] == "connection_refused"
        assert status_all.pruned_stale_details[0]["pid"] == 9599

        # Change the live project after the handshake and verify doctor reads the new path.
        rt1.project_path = r"D:\exp\新的项目.opju"
        assert cli_main(["doctor", "--target", "pid:9501"]) == 0
        chosen = json.loads(capsys.readouterr().out)["selected_instance"]
        assert chosen["pid"] == 9501
        assert chosen["project_path"] == rt1.project_path
        assert chosen["project_verified"]
        assert chosen["origin_version"] == "10.40"
        assert chosen["protocol_version"] == PROTOCOL_VERSION

        # Version text alone leaves the matching wire and methods usable.
        with monkeypatch.context() as versions:
            versions.setattr(bridge_server_mod, "BRIDGE_VERSION", "99.0.0")
            assert cli_main(["doctor", "--target", "pid:9501"]) == 0
        different = json.loads(capsys.readouterr().out)
        assert different["selected_instance"]["bridge_version"] == "99.0.0"
        assert "bundles" in different["warnings"][0]

        # UI-blocked is separate from transport and compatibility errors.
        disp1.pause(modal_dialog_title="Save Changes?")
        try:
            assert cli_main(["doctor", "--target", "pid:9501"]) == 1
            blocked = json.loads(capsys.readouterr().out)
            assert blocked["error"]["code"] == ErrorCode.ORIGIN_UI_BLOCKED
            assert blocked["selected_instance"]["project_path"] is None
            assert blocked["selected_instance"]["project_verified"] is False
            assert "Save Changes?" in blocked["summary"]
        finally:
            disp1.resume()

        # Inherited pinned mode uses the same target selection.
        monkeypatch.setenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", str(s1.handshake_path))
        assert impl.origin_status(OriginBridgeClient(), timeout_s=10.0).pid == 9501
        assert status_budgets[-1] == 10.0
        assert cli_main(["doctor"]) == 0
        pinned_doc = json.loads(capsys.readouterr().out)
        assert pinned_doc["pinned_handshake_mode"]
        assert pinned_doc["selected_instance"]["pid"] == 9501
        assert any(
            "--handshake" in warning and "ORIGIN_MCP_BRIDGE_HANDSHAKE" in warning
            for warning in pinned_doc["warnings"]
        )
        assert cli_main(["doctor", "--target", "pid:9502"]) == 1
        pinned_error = json.loads(capsys.readouterr().out)
        assert pinned_error["error"]["code"] == ErrorCode.ORIGIN_TARGET_NOT_FOUND
        assert pinned_error["selected_instance"] is None
        monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE")

        # 2. status (no target -> lists both)
        rc_st = cli_main(["status"])
        assert rc_st == 0
        st_out = json.loads(capsys.readouterr().out)
        assert st_out["ok"] is True
        assert st_out["data"]["instance_count"] == 2
        assert st_out["data"]["selection_required"] is True

        # 3. status --target
        rc_t = cli_main(["status", "--target", rt1.project_path])
        assert rc_t == 0
        t_out = json.loads(capsys.readouterr().out)
        assert t_out["data"]["pid"] == 9501

        # Public status no longer offers a pause operation.
        with pytest.raises(SystemExit) as rejected:
            cli_main(["status", "--stop"])
        assert rejected.value.code == 2
        assert s1.is_running and s2.is_running
        capsys.readouterr()

        # 5. Mocked native Windows doctor check (no wslpath)
        monkeypatch.setattr(sys, "platform", "win32")
        rc_win_doc = cli_main(["doctor", "--target", "pid:9502"])
        assert rc_win_doc == 0
        win_doc = json.loads(capsys.readouterr().out)
        assert win_doc["runtime_mode"] == "win-to-win"
        assert win_doc["instance_count"] == 2
        assert win_doc["healthy"] is True
        assert win_doc["selected_instance"]["pid"] == 9502
        assert win_doc["selected_instance"]["project_path"] == ""
        assert win_doc["selected_instance"]["project_name"] == "(untitled)"
        assert win_doc["selected_instance"]["project_verified"]

    finally:
        s1.stop()
        s2.stop()


def test_doctor_and_tools_require_update_for_incompatible_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path))
    instances = tmp_path / "origin-mcp" / "instances"
    bad, runtime, _ = _start_mock_instance(
        instances, pid=9510, project_path=r"D:\exp\incompatible.opju"
    )
    dispatch = bad._dispatch_request

    def incompatible_wire(req: dict[str, Any], request_id: str) -> tuple[dict[str, Any], bool]:
        response, stop = dispatch(req, request_id)
        response["protocol_version"] = PROTOCOL_VERSION + 1
        return response, stop

    def missing_rpc(req: dict[str, Any], request_id: str) -> tuple[dict[str, Any], bool]:
        response, stop = dispatch(req, request_id)
        if req["method"] == "heartbeat":
            response["result"]["methods"] = [
                method for method in response["result"]["methods"] if method != "write_worksheet"
            ]
        return response, stop

    try:
        client = OriginBridgeClient()
        monkeypatch.setattr(bad, "_dispatch_request", incompatible_wire)
        assert cli_main(["doctor"]) == 1
        mismatch = json.loads(capsys.readouterr().out)
        assert mismatch["selected_instance"] is None
        assert mismatch["instance_count"] == 1
        assert mismatch["incompatible_candidates"][0]["project_verified"] is False
        assert mismatch["error"]["details"]["bridge_protocol_version"] == PROTOCOL_VERSION + 1
        assert mismatch["error"]["code"] == ErrorCode.INVALID_REQUEST
        assert mismatch["error"]["details"]["update_required"] is True
        assert mismatch["error"]["details"]["update_component"] == "mcp"
        assert "origin-mcp setup" in mismatch["error"]["hint"]
        with pytest.raises(OriginMCPError) as error:
            impl.origin_run_labtalk(client, script='type "must not run";')
        assert error.value.to_dict() == mismatch["error"]

        healthy, healthy_rt, _ = _start_mock_instance(instances, pid=9511, project_path="")
        try:
            assert cli_main(["doctor"]) == 1
            ambiguous = json.loads(capsys.readouterr().out)
            assert ambiguous["error"]["code"] == ErrorCode.AMBIGUOUS_ORIGIN_TARGET
            assert ambiguous["selected_instance"] is None
            assert {item["pid"] for item in ambiguous["error"]["details"]["instances"]} == {
                9510,
                9511,
            }
            status = impl.origin_status(client)
            assert status.instance_count == 2 and status.selection_required
            old, new = sorted(status.instances, key=lambda item: item.pid)
            assert old.compatible is False and not old.project_verified and old.error
            assert new.compatible is True and new.project_verified
            with pytest.raises(OriginMCPError) as err_ambiguous:
                client.for_target()
            assert err_ambiguous.value.code == ErrorCode.AMBIGUOUS_ORIGIN_TARGET
            assert cli_main(["doctor", "--target", "pid:9511"]) == 0
            assert json.loads(capsys.readouterr().out)["selected_instance"]["pid"] == 9511
            for target in ("pid:9510", "incompatible.opju"):
                assert cli_main(["doctor", "--target", target]) == 1
                explicit = json.loads(capsys.readouterr().out)
                assert explicit["error"] == mismatch["error"]
            assert healthy_rt.executed_scripts == []
        finally:
            healthy.stop()

        monkeypatch.setattr(bad, "_dispatch_request", missing_rpc)
        assert cli_main(["doctor"]) == 1
        unsupported = json.loads(capsys.readouterr().out)
        assert unsupported["selected_instance"]["project_path"] == runtime.project_path
        assert unsupported["error"]["details"]["update_component"] == "bridge"
        assert unsupported["error"]["details"]["missing_methods"] == ["write_worksheet"]
        with pytest.raises(OriginMCPError) as error:
            impl.origin_run_labtalk(client, script='type "must not run";')
        assert error.value.to_dict() == unsupported["error"]
        assert runtime.executed_scripts == []

        def unknown_rpc(req: dict[str, Any], request_id: str) -> tuple[dict[str, Any], bool]:
            response, stop = dispatch(req, request_id)
            if req["method"] == "heartbeat":
                response["result"].pop("methods")
            return response, stop

        monkeypatch.setattr(bad, "_dispatch_request", unknown_rpc)
        assert cli_main(["doctor"]) == 1
        unknown = json.loads(capsys.readouterr().out)
        assert unknown["healthy"] is False
        assert "write_worksheet" in unknown["error"]["details"]["unverified_methods"]
        with pytest.raises(OriginMCPError) as unknown_status:
            impl.origin_status(client, target="pid:9510")
        assert unknown_status.value.to_dict() == unknown["error"]
        with pytest.raises(OriginMCPError) as unknown_write:
            impl.origin_run_labtalk(client, script='type "must not run";')
        assert unknown_write.value.to_dict() == unknown["error"]
        assert runtime.executed_scripts == []

        def no_project_guard(req: dict[str, Any], request_id: str) -> tuple[dict[str, Any], bool]:
            response, stop = dispatch(req, request_id)
            if req["method"] == "heartbeat":
                response["result"].pop("project_guard")
            return response, stop

        monkeypatch.setattr(bad, "_dispatch_request", no_project_guard)
        assert cli_main(["doctor"]) == 1
        unguarded = json.loads(capsys.readouterr().out)
        assert unguarded["error"]["details"]["unverified_capability"] == "project_guard"
        with pytest.raises(OriginMCPError) as unguarded_write:
            impl.origin_run_labtalk(client, script='type "must not run";', target="pid:9510")
        assert unguarded_write.value.to_dict() == unguarded["error"]
        assert runtime.executed_scripts == []
    finally:
        bad.stop()


def test_automatic_startup_is_silent_idempotent_and_pid_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Execute installed entry points against real loopback mock bridges."""
    import runpy

    res = install_bridge_apps(tmp_path / "Apps", port=0)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path))
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    inst_dir = tmp_path / "origin-mcp" / "instances"
    fixed = tmp_path / "legacy.json"
    monkeypatch.setenv("ORIGIN_MCP_BRIDGE_PORT", "65536")
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(bridge_server_mod, "_AUTO_START_CLAIMED", False)
    srv_a, _, _ = _start_mock_instance(
        inst_dir, pid=1001, project_path=r"D:\A.opju", automatic=True
    )
    dialogs: list[str] = []
    starts: list[OriginBridgeServer] = []

    def start_test(**kwargs: Any) -> dict[str, Any]:
        if kwargs.get("automatic", False):
            assert kwargs["handshake_path"] == inst_dir / f"bridge-{os.getpid()}.json"
        info = start_bridge(
            **kwargs,
            runtime=_ProjectMockRuntime(r"D:\B.opju"),
            dispatcher=ThreadPumpDispatcher(tick_interval_s=0.01),
        )
        active = get_active_bridge()
        assert active is not None
        starts.append(active)
        return info

    pkg = types.ModuleType("origin_mcp_bridge")
    pkg.__path__ = [str(res.app_dir / "origin_mcp_bridge")]
    srv = types.ModuleType("origin_mcp_bridge.server")
    ux = types.ModuleType("origin_mcp_bridge.ux")
    wire = types.ModuleType("origin_mcp_bridge.wire")
    srv.get_active_bridge = get_active_bridge  # type: ignore[attr-defined]
    srv.start_bridge = start_test  # type: ignore[attr-defined]
    srv.stop_bridge = stop_bridge  # type: ignore[attr-defined]
    srv.claim_automatic_start = bridge_server_mod.claim_automatic_start  # type: ignore[attr-defined]
    ux.append_bridge_log = lambda _msg: None  # type: ignore[attr-defined]
    ux.show_message_box = lambda title, *_a, **_kw: dialogs.append(title)  # type: ignore[attr-defined]
    wire.default_bridge_instances_dir = lambda: inst_dir  # type: ignore[attr-defined]
    wire.default_bridge_instance_path = lambda pid: inst_dir / f"bridge-{pid}.json"  # type: ignore[attr-defined]
    wire.validate_bridge_port = validate_bridge_port  # type: ignore[attr-defined]
    for name, module in (
        (pkg.__name__, pkg),
        (srv.__name__, srv),
        (ux.__name__, ux),
        (wire.__name__, wire),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(importlib, "reload", lambda module: module)
    try:
        # Environment value is rejected before start_bridge, logged quietly.
        runpy.run_path(str(res.app_dir / "autostart_bridge.py"), run_name="__main__")
        assert not starts and not dialogs
        assert "0..65535" in (tmp_path / "origin-mcp" / "bridge.log").read_text()
        # Fresh process simulation; a valid hook starts only once.
        monkeypatch.setattr(bridge_server_mod, "_AUTO_START_CLAIMED", False)
        monkeypatch.setenv("ORIGIN_MCP_BRIDGE_PORT", "0")
        for _ in range(2):
            runpy.run_path(str(res.app_dir / "autostart_bridge.py"), run_name="__main__")
        assert len(starts) == 1 and starts[0].automatic and starts[0].is_running
        assert not fixed.exists() and srv_a.is_running and srv_a.handshake_path.exists()
        client = OriginBridgeClient(instances_dir=inst_dir, legacy_handshake_path=fixed)
        assert impl.origin_status(client).instance_count == 2
        assert impl.origin_status(client, target="B.opju").pid == os.getpid()
        assert impl.origin_status(client, target="A.opju").pid == 1001
        with pytest.raises(OriginMCPError) as err:
            impl.origin_list_project(client)
        assert err.value.code == ErrorCode.AMBIGUOUS_ORIGIN_TARGET

        # Automatic-only installer deploys no Gallery/manual start entry.
        assert not (res.app_dir / "toggle_bridge.py").exists()
        assert starts[0].is_running and not dialogs
        # Explicit RPC stop disconnects only that instance; repeating the hook
        # in this process (for example a system recompile) cannot reconnect.
        stopped = client.for_target(f"pid:{os.getpid()}").stop_bridge()
        assert stopped["stopped"] is True
        deadline = time.monotonic() + 3
        while starts[0].handshake_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not starts[0].is_running and not starts[0].handshake_path.exists()
        assert srv_a.is_running and srv_a.handshake_path.exists()
        with pytest.raises(OriginMCPError) as unavailable:
            impl.origin_list_project(client, target=f"pid:{os.getpid()}")
        assert unavailable.value.code == ErrorCode.ORIGIN_TARGET_NOT_FOUND
        runpy.run_path(str(res.app_dir / "autostart_bridge.py"), run_name="__main__")
        assert len(starts) == 1

    finally:
        stop_bridge()
        srv_a.stop()


@pytest.mark.parametrize("mode", ["other_apps", "shared_apps", "locked", "replaced"])
def test_uninstall_stops_only_bridges_in_the_verified_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    from origin_mcp import paths as paths_mod

    shared_apps = mode == "shared_apps"

    apps, uff = tmp_path / "Apps", tmp_path / "User Files"
    other_apps = apps if shared_apps else tmp_path / "Other Apps"
    other_uff = tmp_path / "Other Profile"
    uff.mkdir()
    other_uff.mkdir()
    other_apps.mkdir(exist_ok=True)
    ini = uff / "Origin.ini"
    original = b"[Config]\nOgs1=UserEvent\n"
    ini.write_bytes(original)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path / "Temp"))
    monkeypatch.delenv("ORIGIN_MCP_APPS_DIR", raising=False)
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setattr(paths_mod, "origin_profile_apps_dir", lambda: apps)
    install_bridge_apps(apps, auto_start=True, origin_user_files=uff)
    before = ini.read_bytes()

    class ProfileRuntime(_ProjectMockRuntime):
        def __init__(self, project: str, profile: Path, app_dir: Path) -> None:
            super().__init__(project)
            self.profile, self.app_dir = profile, app_dir

        def eval_str(self, expr: str) -> str:
            return {"%Y": str(self.profile), "%@A": str(self.app_dir)}.get(expr, "")

    instances = tmp_path / "Temp" / "origin-mcp" / "instances"
    a, _, _ = _start_mock_instance(
        instances,
        pid=30101,
        project_path="A.opju",
        runtime=ProfileRuntime("A.opju", uff, apps),
        automatic=True,
    )
    b, _, _ = _start_mock_instance(
        instances,
        pid=30102,
        project_path="B.opju",
        runtime=ProfileRuntime("B.opju", other_uff, other_apps),
        automatic=True,
    )
    try:
        command = ["uninstall-bridge", "--apps-dir", str(apps), "--origin-user-files", str(uff)]
        if mode in ("locked", "replaced"):
            saved = a.handshake_path.read_bytes()
            other_saved = b.handshake_path.read_bytes()
            unlink = Path.unlink

            def locked_unlink(path: Path, *args: Any, **kwargs: Any) -> None:
                if path == a.handshake_path:
                    raise PermissionError("Windows sharing violation")
                unlink(path, *args, **kwargs)

            with monkeypatch.context() as locked:
                locked.setattr(Path, "unlink", locked_unlink)
                assert cli_main(command) == 1
                partial = json.loads(capsys.readouterr().err)
                assert partial["failed_step"] == "running_bridges"
                assert partial["stopped_pids"] == [30101]
                assert partial["steps"]["startup_registration"] == "complete"
                deadline = time.monotonic() + 3
                while a.is_running and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert not a.is_running and a.handshake_path.read_bytes() == saved
                assert b.is_running and b.handshake_path.read_bytes() == other_saved
            if mode == "replaced":
                replacement = json.loads(saved)
                replacement["token"] = "e" * 64
                a.handshake_path.write_text(json.dumps(replacement), encoding="utf-8")
                new_bytes = a.handshake_path.read_bytes()
                assert cli_main(command) == 1
                failure = json.loads(capsys.readouterr().err)
                assert "replaced" in failure["error"]["message"]
                assert a.handshake_path.read_bytes() == new_bytes
                assert b.handshake_path.read_bytes() == other_saved
                # The replacement is unknown to the uninstall; simulated owner
                # removes its own entry before retrying.
                a.handshake_path.unlink()
        rc = cli_main(command)
        captured = capsys.readouterr()
        if shared_apps:
            assert rc == 1
            err = json.loads(captured.err)
            assert err["failed_step"] == "scope"
            assert "shared Apps directory" in err["error"]["message"]
            assert a.is_running and b.is_running and ini.read_bytes() == before
            assert (apps / APP_NAME).is_dir()
        else:
            assert rc == 0, captured.err
            report = json.loads(captured.out)
            assert report["stopped_pids"] == [30101]
            assert not (instances / "bridge-30101.json").exists()
            assert (instances / "bridge-30102.json").exists()
            assert b.is_running and ini.read_bytes() == original
            assert not (apps / APP_NAME).exists()
    finally:
        a.stop()
        b.stop()


def test_discovery_retry_failure_details_and_for_target_skips_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Timeout retry, structured unreachable_details, aligned doctor errors, lean for_target."""
    monkeypatch.delenv("ORIGIN_MCP_BRIDGE_HANDSHAKE", raising=False)
    monkeypatch.setenv("ORIGIN_MCP_TEMP_DIR", str(tmp_path))

    inst_dir = tmp_path / "origin-mcp" / "instances"
    inst_dir.mkdir(parents=True)
    legacy_hs = tmp_path / "origin-mcp" / "bridge.json"

    s1, _, _ = _start_mock_instance(inst_dir, pid=41001, project_path=r"D:\exp\only.opju")
    try:
        client = OriginBridgeClient(instances_dir=inst_dir, legacy_handshake_path=legacy_hs)
        assert client._discovery_timeout_s >= 2.5
        assert client._heartbeat_timeout_s >= 2.5

        # 1. Transient single TimeoutError on heartbeat is retried once and succeeds.
        real_raw_rpc = client._raw_rpc
        hb_calls = 0

        def _flaky_hb(hs: HandshakeInfo, method: str, *args: Any, **kwargs: Any) -> Any:
            nonlocal hb_calls
            if method == "heartbeat":
                hb_calls += 1
                if hb_calls == 1:
                    raise TimeoutError("simulated transient stall")
            return real_raw_rpc(hs, method, *args, **kwargs)

        with monkeypatch.context() as flaky_ctx:
            flaky_ctx.setattr(client, "_raw_rpc", _flaky_hb)
            disc = client.discover_instances(include_status=False, prune_stale=False)
        assert [i.pid for i in disc.instances] == [41001]
        assert hb_calls == 2

        # 2. Persistent timeout exhausts 1 retry, reports structured details, omits legacy path.
        hb_calls = 0

        def _always_timeout(
            _self: OriginBridgeClient,
            hs: HandshakeInfo,
            method: str,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            nonlocal hb_calls
            if method == "heartbeat":
                hb_calls += 1
                raise TimeoutError("persistent stall")
            return real_raw_rpc(hs, method, *args, **kwargs)

        with monkeypatch.context() as timeout_ctx:
            timeout_ctx.setattr(
                bridge_client_mod.OriginBridgeClient,
                "_raw_rpc",
                _always_timeout,
            )
            with pytest.raises(OriginMCPError) as exc_ft:
                client.for_target(None)
            assert hb_calls == 2
            assert exc_ft.value.code == ErrorCode.BRIDGE_UNREACHABLE
            assert "timed out" in exc_ft.value.message.lower()
            assert "legacy_handshake_path" not in exc_ft.value.details
            assert exc_ft.value.details["unreachable_files"] == [str(s1.handshake_path)]
            assert exc_ft.value.details["unreachable_details"][0]["reason"] == "timeout"

            # origin_status and doctor emit the exact same empty-instance details schema.
            with pytest.raises(OriginMCPError) as exc_st:
                impl.origin_status(client)
            assert exc_st.value.details == exc_ft.value.details

            assert cli_main(["doctor"]) == 1
        doc_out = json.loads(capsys.readouterr().out)
        assert doc_out["error"]["details"] == exc_ft.value.details
        assert "pruned_stale_count" not in doc_out["error"]["details"]
        assert "legacy_handshake_path" not in doc_out["error"]["details"]

        # 3. AUTH_FAILED and ECONNREFUSED are NOT retried.
        auth_calls = 0

        def _auth_fail(hs: HandshakeInfo, method: str, *args: Any, **kwargs: Any) -> Any:
            nonlocal auth_calls
            auth_calls += 1
            return BridgeResponse(
                protocol_version=PROTOCOL_VERSION,
                request_id="r1",
                ok=False,
                error=OriginMCPError(ErrorCode.AUTH_FAILED, "bad token").to_payload(),
            )

        monkeypatch.setattr(client, "_raw_rpc", _auth_fail)
        auth_disc = client.discover_instances(include_status=False, prune_stale=False)
        assert auth_calls == 1
        assert auth_disc.unreachable_details[0].reason == "auth_failed"

        refused_calls = 0

        def _refused(hs: HandshakeInfo, method: str, *args: Any, **kwargs: Any) -> Any:
            nonlocal refused_calls
            refused_calls += 1
            raise OriginMCPError(
                ErrorCode.BRIDGE_UNREACHABLE,
                "refused",
                details={"connection_refused": True},
            )

        monkeypatch.setattr(client, "_raw_rpc", _refused)
        ref_disc = client.discover_instances(include_status=False, prune_stale=False)
        assert refused_calls == 1
        assert ref_disc.unreachable_details[0].reason == "connection_refused"

        # 4. for_target skips UI-thread `status` RPC for single instance & explicit pid:<N>.
        methods_seen: list[str] = []

        def _spy_rpc(hs: HandshakeInfo, method: str, *args: Any, **kwargs: Any) -> Any:
            methods_seen.append(method)
            return real_raw_rpc(hs, method, *args, **kwargs)

        monkeypatch.setattr(client, "_raw_rpc", _spy_rpc)
        client.for_target(None)
        assert methods_seen == ["heartbeat"]
        methods_seen.clear()
        client.for_target("pid:41001")
        assert methods_seen == ["heartbeat"]

        # With 2 live instances, direct pid: skips status while name matching queries status.
        s2, _, _ = _start_mock_instance(inst_dir, pid=41002, project_path=r"D:\exp\second.opju")
        try:
            methods_seen.clear()
            client.for_target("pid:41002")
            assert "status" not in methods_seen
            methods_seen.clear()
            client.for_target("second.opju")
            assert "status" in methods_seen
        finally:
            s2.stop()
    finally:
        s1.stop()
