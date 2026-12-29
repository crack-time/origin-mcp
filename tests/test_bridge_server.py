"""Unit tests for OriginBridgeServer threading, serialization, stall vs busy, and runtime."""

from __future__ import annotations

import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from origin_mcp.bridge.dispatcher import ThreadPumpDispatcher
from origin_mcp.bridge.runtime import EmbeddedOriginRuntime
from origin_mcp.bridge.server import (
    OriginBridgeServer,
    get_active_bridge,
    start_bridge,
    stop_bridge,
)
from origin_mcp.bridge.wire import PROTOCOL_VERSION, recv_frame, send_frame
from origin_mcp.bridge_client import OriginBridgeClient
from origin_mcp.protocol import ErrorCode, OriginMCPError


class _FakeRuntime:
    """Thread-checking fake Origin runtime verifying strict UI-thread serialization."""

    def __init__(self) -> None:
        self.ui_thread_ids: list[int] = []
        self.active_calls = 0
        self.max_concurrent_calls = 0
        self._lock = threading.Lock()
        self.delay_s = 0.0
        self.call_count = 0

    def get_origin_version(self) -> str:
        return "10.40"

    def get_status(self) -> dict[str, Any]:
        return {
            "origin_version": "10.40",
            "project_path": r"C:\work\test.opju",
            "active_window": "Graph1",
            "active_folder": "/Results",
            "visible": True,
        }

    def eval_str(self, expr: str) -> str:
        return f"str({expr})"

    def eval_float(self, expr: str) -> float:
        return 42.5

    def run_labtalk(
        self, script: str, *, capture_log: bool = True, read_only: bool = False
    ) -> dict[str, Any]:
        tid = threading.get_ident()
        with self._lock:
            self.call_count += 1
            self.active_calls += 1
            self.max_concurrent_calls = max(self.max_concurrent_calls, self.active_calls)
            self.ui_thread_ids.append(tid)
        try:
            if self.delay_s > 0:
                time.sleep(self.delay_s)
            return {
                "ok": True,
                "log": f"ran:{script.strip()}" if capture_log else "",
                "elapsed_ms": 1.0,
                "active_window": "Graph1",
            }
        finally:
            with self._lock:
                self.active_calls -= 1


def test_bridge_server_auth_serialization_and_clean_shutdown(tmp_path: Path) -> None:
    hs_path = tmp_path / "bridge.json"
    runtime = _FakeRuntime()
    runtime.delay_s = 0.03
    dispatcher = ThreadPumpDispatcher(tick_interval_s=0.01)
    server = OriginBridgeServer(
        runtime=runtime,
        dispatcher=dispatcher,
        port=0,
        handshake_path=hs_path,
    )
    info = server.start()
    try:
        assert hs_path.is_file()
        assert info["port"] == server.port
        assert len(info["token"]) == 64

        # 1. Wrong Bearer token is rejected with AUTH_FAILED.
        with socket.create_connection((server.host, server.port), timeout=2.0) as sock:
            send_frame(
                sock,
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "request_id": "bad-auth",
                    "token": "0" * 64,
                    "method": "heartbeat",
                    "params": {},
                },
            )
            resp = recv_frame(sock)
            assert resp["ok"] is False
            assert resp["error"]["code"] == "AUTH_FAILED"

        # 2. Concurrent requests serialize strictly onto one UI thread.
        client = OriginBridgeClient(handshake_path=hs_path)
        with ThreadPoolExecutor(max_workers=5) as pool:
            futs = [pool.submit(client.run_labtalk, f"type {i};") for i in range(6)]
            results = [f.result() for f in futs]

        assert all(r["ok"] for r in results)
        assert runtime.max_concurrent_calls == 1
        assert len(set(runtime.ui_thread_ids)) == 1

        # 3. Clean stop_bridge RPC returns ACK and removes handshake file.
        stop_resp = client.stop_bridge()
        assert stop_resp["stopped"] is True

        deadline = time.monotonic() + 2.0
        while hs_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not hs_path.exists()
        assert not server.is_running
    finally:
        server.stop()


def test_heartbeat_and_cancelled_zombie_during_modal_dialog_ui_stall(tmp_path: Path) -> None:
    """Pitfall 17 + H7 regression: modal dialog -> ORIGIN_UI_BLOCKED; timed-out task cancelled."""
    hs_path = tmp_path / "bridge.json"
    runtime = _FakeRuntime()
    dispatcher = ThreadPumpDispatcher(tick_interval_s=0.01)
    server = OriginBridgeServer(
        runtime=runtime,
        dispatcher=dispatcher,
        port=0,
        handshake_path=hs_path,
    )
    server.start()
    try:
        client = OriginBridgeClient(handshake_path=hs_path, heartbeat_timeout_s=1.0)
        dispatcher.pause(modal_dialog_title="Python script may be running")

        t0 = time.monotonic()
        hb = client.heartbeat()
        elapsed = time.monotonic() - t0
        assert hb.alive is True
        assert hb.ui_blocked is True
        assert hb.modal_dialog_title == "Python script may be running"
        assert elapsed < 0.5

        with pytest.raises(OriginMCPError) as exc_info:
            client.run_labtalk('type "zombie";', timeout=0.15)
        assert exc_info.value.code == ErrorCode.ORIGIN_UI_BLOCKED
        assert exc_info.value.hint is not None

        # Resume UI thread: the timed-out zombie task MUST NOT execute!
        dispatcher.resume()
        time.sleep(0.08)
        assert runtime.call_count == 0

        # Fresh request after dismissal succeeds cleanly.
        res = client.run_labtalk('type "recovered";', timeout=2.0)
        assert res["ok"] is True
        assert "recovered" in res["log"]
        assert runtime.call_count == 1
    finally:
        dispatcher.resume()
        server.stop()


def test_slow_busy_ui_returns_timeout_not_origin_ui_blocked(tmp_path: Path) -> None:
    """M2 regression: legitimate long-running LabTalk returns TIMEOUT, not ORIGIN_UI_BLOCKED."""
    hs_path = tmp_path / "bridge.json"
    runtime = _FakeRuntime()
    runtime.delay_s = 0.6
    dispatcher = ThreadPumpDispatcher(tick_interval_s=0.01)
    server = OriginBridgeServer(
        runtime=runtime,
        dispatcher=dispatcher,
        port=0,
        handshake_path=hs_path,
    )
    server.start()
    try:
        client = OriginBridgeClient(handshake_path=hs_path, heartbeat_timeout_s=1.0)
        with pytest.raises(OriginMCPError) as exc_info:
            client.run_labtalk('type "slow_import";', timeout=0.15)
        assert exc_info.value.code == ErrorCode.TIMEOUT
        assert exc_info.value.details.get("ui_busy") is True
        assert exc_info.value.details.get("ui_blocked") is False
    finally:
        server.stop()


def test_stop_bridge_clears_active_singleton_before_deferred_teardown(tmp_path: Path) -> None:
    """M4 regression: stop_bridge RPC clears _ACTIVE_BRIDGE immediately before deferred stop."""
    hs_path = tmp_path / "bridge.json"
    runtime = _FakeRuntime()
    dispatcher = ThreadPumpDispatcher(tick_interval_s=0.01)
    try:
        start_bridge(port=0, handshake_path=hs_path, runtime=runtime, dispatcher=dispatcher)
        assert get_active_bridge() is not None
        client = OriginBridgeClient(handshake_path=hs_path)
        resp = client.stop_bridge()
        assert resp["stopped"] is True
        # Immediately cleared (zero 30 ms race window!).
        assert get_active_bridge() is None
    finally:
        stop_bridge()


def test_embedded_origin_runtime_dirty_check_pe_search_and_clean_doc() -> None:
    """C8 + H8 + N1 + N5a: doc -mg __omcp_mod dirty guard, pe.search(), Notes.show=False."""

    class _FakeNotes:
        def __init__(self, name: str) -> None:
            self.name = name
            self.text = ""
            self.show = True
            self.destroyed = False

        def destroy(self) -> None:
            self.destroyed = True

    class _FakePE:
        def __init__(self, folder: str) -> None:
            self._folder = folder

        def search(self) -> str:
            return self._folder

    class _FakeOriginPro:
        def __init__(self) -> None:
            self.commands: list[str] = []
            self.notes_created: list[_FakeNotes] = []
            self.fail_on_user_script = False
            self.return_none_notes = False
            self.project_is_dirty = False
            self.pe: _FakePE | None = _FakePE("/ResultsPE")
            self._vars: dict[str, int] = {}

        def lt_float(self, expr: str) -> float:
            return 10.40 if expr == "@V" else 0.0

        def lt_int(self, expr: str) -> int:
            assert expr != "doc.modified", "N1 regression: doc.modified does not exist in Origin!"
            if expr == "type.redirection":
                return 1
            if expr == "__omcp_mod":
                return self._vars.get("__omcp_mod", 1)
            return 0

        def get_lt_str(self, name: str) -> str:
            return {
                "%H": "Graph7",
                "%X": r"C:\proj\\",
                "%G": "demo",
                "type.notes$": "OldNote",
                "__omcp_pwd": "/ResultsFallback",
            }.get(name, "")

        def get_show(self) -> bool:
            return True

        def new_notes(self, name: str = "") -> _FakeNotes | None:
            if self.return_none_notes:
                return None
            n = _FakeNotes(name or "Notes1")
            self.notes_created.append(n)
            return n

        def lt_exec(self, script: str) -> bool:
            self.commands.append(script)
            if "doc -mg __omcp_mod;" in script:
                self._vars["__omcp_mod"] = 1 if self.project_is_dirty else 0
            if "del -v __omcp_mod;" in script:
                self._vars.pop("__omcp_mod", None)
            if "BOOM_SCRIPT" in script and self.fail_on_user_script:
                raise RuntimeError("Origin LabTalk exception")
            if 'type "captured_line";' in script and self.notes_created:
                self.notes_created[-1].text = "captured_line\n"
            return True

    fake_op = _FakeOriginPro()
    rt = EmbeddedOriginRuntime(op_module=fake_op)

    # N5a: Uses op.pe.search() directly when available
    st = rt.get_status()
    assert st["origin_version"] == "10.40"
    assert st["active_window"] == "Graph7"
    assert st["active_folder"] == "/ResultsPE"

    # Fallback path cleans up __omcp_pwd$ when op.pe is absent
    fake_op.pe = None
    st_fb = rt.get_status()
    assert st_fb["active_folder"] == "/ResultsFallback"
    assert any("del -vs __omcp_pwd$;" in c for c in fake_op.commands)

    # N1a: Clean project (__omcp_mod == 0) restores doc -s; and deletes __omcp_mod
    fake_op.project_is_dirty = False
    res = rt.run_labtalk('type "captured_line";', capture_log=True, read_only=True)
    assert res["ok"] is True
    assert res["log"] == "captured_line\n"
    assert fake_op.notes_created[-1].show is False
    assert fake_op.notes_created[-1].destroyed is True
    assert not any('win -a "' in c for c in fake_op.commands)
    assert any("win -a %(__omcp_prev$);" in c for c in fake_op.commands)
    assert not any("win -h 1 OMCPlog" in c for c in fake_op.commands)
    assert "int __omcp_mod = 1; doc -mg __omcp_mod;" in fake_op.commands
    assert "del -v __omcp_mod;" in fake_op.commands
    assert "doc -s;" in fake_op.commands

    # N1b: Dirty project (__omcp_mod == 1) MUST NEVER call doc -s; (preserves unsaved edits!)
    fake_op.commands.clear()
    fake_op.project_is_dirty = True
    rt.run_labtalk('type "captured_line";', capture_log=True, read_only=True)
    assert "int __omcp_mod = 1; doc -mg __omcp_mod;" in fake_op.commands
    assert "del -v __omcp_mod;" in fake_op.commands
    assert "doc -s;" not in fake_op.commands

    # H8: If op.new_notes() returns None, raise explicitly instead of silently dropping logs.
    fake_op.return_none_notes = True
    with pytest.raises(RuntimeError, match="returned None"):
        rt.run_labtalk('type "lost";', capture_log=True)
    fake_op.return_none_notes = False

    # Even when user script throws, Notes window is destroyed and redirection restored.
    fake_op.fail_on_user_script = True
    with pytest.raises(RuntimeError, match="Origin LabTalk exception"):
        rt.run_labtalk("BOOM_SCRIPT;", capture_log=True)
    assert fake_op.notes_created[-1].destroyed is True
    assert any(c.startswith("type.redirection = 1;") for c in fake_op.commands[-2:])


def test_port_bind_permission_error_falls_back_to_ephemeral_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WinError 10013 / EACCES on fixed port automatically falls back to OS ephemeral port 0."""
    hs_path = tmp_path / "bridge.json"
    runtime = _FakeRuntime()
    dispatcher = ThreadPumpDispatcher(tick_interval_s=0.01)

    orig_bind = socket.socket.bind
    attempted_ports: list[int] = []

    def _patched_bind(self_sock: socket.socket, addr: Any) -> None:
        if isinstance(addr, tuple) and len(addr) == 2:
            port = int(addr[1])
            attempted_ports.append(port)
            if port == 47631:
                raise PermissionError(13, "WinError 10013 excluded Hyper-V port")
        orig_bind(self_sock, addr)

    monkeypatch.setattr(socket.socket, "bind", _patched_bind)

    server = OriginBridgeServer(
        runtime=runtime,
        dispatcher=dispatcher,
        port=47631,
        handshake_path=hs_path,
    )
    info = server.start()
    try:
        assert attempted_ports == [47631, 0]
        assert info["port"] == server.port
        assert server.port > 0
        assert server.port != 47631
        assert hs_path.is_file()

        # Client discovers the actual ephemeral port from bridge.json and connects cleanly.
        client = OriginBridgeClient(handshake_path=hs_path)
        hb = client.heartbeat()
        assert hb.alive is True
    finally:
        server.stop()


def test_fatal_bind_failure_stops_dispatcher_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If even ephemeral port 0 bind fails, dispatcher.stop() is called to avoid Win32 leaks."""
    hs_path = tmp_path / "bridge.json"
    runtime = _FakeRuntime()
    dispatcher = ThreadPumpDispatcher(tick_interval_s=0.01)

    stop_called = False
    orig_stop = dispatcher.stop

    def _tracked_stop() -> None:
        nonlocal stop_called
        stop_called = True
        orig_stop()

    monkeypatch.setattr(dispatcher, "stop", _tracked_stop)

    def _always_fail_bind(_self_sock: socket.socket, _addr: Any) -> None:
        raise PermissionError(13, "Fatal socket bind failure")

    monkeypatch.setattr(socket.socket, "bind", _always_fail_bind)

    server = OriginBridgeServer(
        runtime=runtime,
        dispatcher=dispatcher,
        port=47631,
        handshake_path=hs_path,
    )
    with pytest.raises(PermissionError, match="Fatal socket bind failure"):
        server.start()
    assert stop_called is True
    assert not hs_path.exists()
