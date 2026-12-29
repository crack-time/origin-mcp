"""Unit tests for OriginBridgeServer threading, serialization, heartbeat under stall, and stop."""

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
from origin_mcp.bridge.server import OriginBridgeServer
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

    def run_labtalk(self, script: str, *, capture_log: bool = True) -> dict[str, Any]:
        tid = threading.get_ident()
        with self._lock:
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


def test_heartbeat_succeeds_immediately_during_modal_dialog_ui_stall(tmp_path: Path) -> None:
    """Pitfall 17 regression: modal dialog blocks UI thread while IO heartbeat stays alive."""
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
        # Simulate a modal dialog blocking Origin's UI thread.
        dispatcher.pause(modal_dialog_title="Python script may be running")

        t0 = time.monotonic()
        hb = client.heartbeat()
        elapsed = time.monotonic() - t0
        assert hb.alive is True
        assert hb.ui_blocked is True
        assert hb.modal_dialog_title == "Python script may be running"
        assert elapsed < 0.5

        # UI-thread RPC times out and reports ORIGIN_UI_BLOCKED (NOT BRIDGE_UNREACHABLE).
        with pytest.raises(OriginMCPError) as exc_info:
            client.run_labtalk('type "hello";', timeout=0.2)
        assert exc_info.value.code == ErrorCode.ORIGIN_UI_BLOCKED
        assert exc_info.value.hint is not None

        # After user dismisses modal dialog, UI thread recovers cleanly.
        dispatcher.resume()
        res = client.run_labtalk('type "recovered";', timeout=2.0)
        assert res["ok"] is True
        assert "recovered" in res["log"]
    finally:
        dispatcher.resume()
        server.stop()


def test_embedded_origin_runtime_captures_log_and_restores_state_on_error() -> None:
    """Verify EmbeddedOriginRuntime uses hidden Notes redirection and cleans up in finally."""

    class _FakeNotes:
        def __init__(self, name: str) -> None:
            self.name = name
            self.text = ""
            self.destroyed = False

        def destroy(self) -> None:
            self.destroyed = True

    class _FakeOriginPro:
        def __init__(self) -> None:
            self.commands: list[str] = []
            self.notes_created: list[_FakeNotes] = []
            self.fail_on_user_script = False

        def lt_float(self, expr: str) -> float:
            return 10.40 if expr == "@V" else 0.0

        def lt_int(self, expr: str) -> int:
            return 1 if expr == "type.redirection" else 0

        def get_lt_str(self, name: str) -> str:
            return {"%H": "Graph7", "%X": r"C:\proj\\", "%G": "demo", "type.notes$": "OldNote"}.get(
                name, ""
            )

        def get_show(self) -> bool:
            return True

        def new_notes(self, name: str = "") -> _FakeNotes:
            n = _FakeNotes(name or "Notes1")
            self.notes_created.append(n)
            return n

        def lt_exec(self, script: str) -> bool:
            self.commands.append(script)
            if "BOOM_SCRIPT" in script and self.fail_on_user_script:
                raise RuntimeError("Origin LabTalk exception")
            if 'type "captured_line";' in script and self.notes_created:
                self.notes_created[-1].text = "captured_line\n"
            return True

    fake_op = _FakeOriginPro()
    rt = EmbeddedOriginRuntime(op_module=fake_op)

    st = rt.get_status()
    assert st["origin_version"] == "10.40"
    assert st["active_window"] == "Graph7"

    res = rt.run_labtalk('type "captured_line";', capture_log=True)
    assert res["ok"] is True
    assert res["log"] == "captured_line\n"
    assert fake_op.notes_created[-1].destroyed is True
    assert any("type.redirection = 2;" in c for c in fake_op.commands)
    assert any("type.redirection = 1;" in c for c in fake_op.commands)
    assert any('win -a "Graph7";' in c for c in fake_op.commands)

    # Even when user script throws, Notes window is destroyed and redirection restored.
    fake_op.fail_on_user_script = True
    with pytest.raises(RuntimeError, match="Origin LabTalk exception"):
        rt.run_labtalk("BOOM_SCRIPT;", capture_log=True)
    assert fake_op.notes_created[-1].destroyed is True
    assert fake_op.commands[-1].startswith("type.redirection = 1;")
