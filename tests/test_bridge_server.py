"""Unit tests for OriginBridgeServer threading, serialization, stall vs busy, and runtime."""

from __future__ import annotations

import atexit
import importlib
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from origin_mcp.bridge import server as bridge_server_mod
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

    def write_worksheet(
        self,
        *,
        book_name: str,
        columns: list[dict[str, Any]],
        sheet_index: int | None = None,
        sheet_name: str | None = None,
        start_row: int = 1,
        tail_policy: str = "clear_target_cols",
    ) -> dict[str, Any]:
        raise NotImplementedError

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


def test_bridge_server_auth_serialization_and_clean_shutdown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hs_path = tmp_path / "bridge.json"
    runtime = _FakeRuntime()
    runtime.delay_s = 0.03
    dispatcher = ThreadPumpDispatcher(tick_interval_s=0.01)

    # H1 regression: reloading bridge.server does NOT register duplicate atexit handlers.
    atexit_calls: list[Any] = []

    def _spy_atexit(fn: Any) -> Any:
        atexit_calls.append(fn)
        return fn

    monkeypatch.setattr(atexit, "register", _spy_atexit)
    importlib.reload(bridge_server_mod)
    assert atexit_calls == []

    # H3 regression: concurrent stop() while indicator.deactivate() blocks does NOT deadlock.
    deactivate_entered = threading.Event()
    allow_deactivate_exit = threading.Event()

    class _BlockingIndicator:
        def activate(self, **_kwargs: Any) -> None:
            return None

        def deactivate(self) -> None:
            deactivate_entered.set()
            allow_deactivate_exit.wait(timeout=2.0)

    try:
        start_bridge(port=0, handshake_path=hs_path, runtime=runtime, dispatcher=dispatcher)
        server = get_active_bridge()
        assert server is not None
        assert hs_path.is_file()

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

        # 3. stop_bridge RPC clears _ACTIVE_BRIDGE immediately before deferred stop.
        stop_resp = client.stop_bridge()
        assert stop_resp["stopped"] is True
        assert get_active_bridge() is None

        deadline = time.monotonic() + 2.0
        while hs_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not hs_path.exists()
        assert not server.is_running

        # 4. Concurrent stop() calls must not deadlock on _shutdown_lock (H3).
        s2 = OriginBridgeServer(
            runtime=runtime,
            dispatcher=ThreadPumpDispatcher(tick_interval_s=0.01),
            port=0,
            handshake_path=tmp_path / "bridge2.json",
            status_indicator=_BlockingIndicator(),  # type: ignore[arg-type]
        )
        s2.start()
        t_stop1 = threading.Thread(target=s2.stop)
        t_stop1.start()
        assert deactivate_entered.wait(timeout=1.0)
        # Second stop() from UI/owner-close returns immediately without blocking on lock!
        t0 = time.monotonic()
        s2.stop()
        assert time.monotonic() - t0 < 0.25
        allow_deactivate_exit.set()
        t_stop1.join(timeout=2.0)
        assert not t_stop1.is_alive()
    finally:
        allow_deactivate_exit.set()
        stop_bridge()


def test_heartbeat_and_cancelled_zombie_during_modal_dialog_ui_stall(tmp_path: Path) -> None:
    """Modal dialog -> ORIGIN_UI_BLOCKED; timed-out task cancelled; stop_bridge succeeds."""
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
        assert hb.alive is True
        assert hb.ui_blocked is True
        assert hb.modal_dialog_title == "Python script may be running"
        assert time.monotonic() - t0 < 0.5

        with pytest.raises(OriginMCPError) as exc_info:
            client.run_labtalk('type "zombie";', timeout=0.15)
        assert exc_info.value.code == ErrorCode.ORIGIN_UI_BLOCKED
        assert exc_info.value.hint is not None

        # Resume UI thread: the timed-out zombie task MUST NOT execute!
        dispatcher.resume()
        time.sleep(0.08)
        assert runtime.call_count == 0

        res = client.run_labtalk('type "recovered";', timeout=2.0)
        assert res["ok"] is True
        assert runtime.call_count == 1

        # Clean stop succeeds even while modal dialog is active.
        dispatcher.pause(modal_dialog_title="Save Changes?")
        stop_res = client.stop_bridge(timeout=1.0)
        assert stop_res["stopped"] is True
    finally:
        dispatcher.resume()
        server.stop()


def test_slow_busy_ui_returns_timeout_not_origin_ui_blocked(tmp_path: Path) -> None:
    """Legitimate long-running LabTalk returns TIMEOUT, not ORIGIN_UI_BLOCKED."""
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


def test_embedded_origin_runtime_register_z_capture_and_pe_search() -> None:
    """Verify EmbeddedOriginRuntime uses in-memory %Z (type.redirection=2048) and pe.search()."""

    class _FakePE:
        def __init__(self, folder: str) -> None:
            self._folder = folder

        def search(self) -> str:
            return self._folder

    class _FakeOriginPro:
        def __init__(self) -> None:
            self.commands: list[str] = []
            self.fail_on_user_script = False
            self.pe: _FakePE | None = _FakePE("/ResultsPE")
            self._z_buf = "previous_z"
            self._redir = 1
            self.project_parts = {"%X": r"C:\proj\\", "%G": "demo"}
            self.fail_project_read = False

        def lt_float(self, expr: str) -> float:
            return 10.40 if expr == "@V" else 0.0

        def lt_int(self, expr: str) -> int:
            assert expr != "doc.modified", "doc.modified does not exist in Origin!"
            return self._redir if expr == "type.redirection" else 0

        def get_lt_str(self, name: str) -> str:
            if name == "%Z":
                return self._z_buf
            if name in ("%X", "%G"):
                if self.fail_project_read:
                    raise RuntimeError("fixture project read failed")
                return self.project_parts.get(name, "")
            return {
                "%H": "Graph7",
                "%X": r"C:\proj\\",
                "%G": "demo",
                "__omcp_pwd": "/ResultsFallback",
            }.get(name, "")

        def set_lt_str(self, name: str, val: str) -> bool:
            if name == "%Z":
                self._z_buf = val
            return True

        def get_show(self) -> bool:
            return True

        def lt_exec(self, script: str) -> bool:
            self.commands.append(script)
            if "type.redirection = 2048;" in script:
                self._z_buf = ""
                self._redir = 2048
            elif "type.redirection = 1;" in script:
                self._redir = 1
            if "BOOM_SCRIPT" in script and self.fail_on_user_script:
                raise RuntimeError("Origin LabTalk exception")
            if 'type "captured_line";' in script and self._redir == 2048:
                self._z_buf += "captured_line\r\n"
            return True

    fake_op = _FakeOriginPro()
    rt = EmbeddedOriginRuntime(op_module=fake_op)

    st = rt.get_status()
    assert st["origin_version"] == "10.40"
    assert st["active_window"] == "Graph7"
    assert st["active_folder"] == "/ResultsPE"
    assert st["project_path"] == r"C:\proj\demo.opju"
    fake_op.project_parts = {"%G": "Untitled"}
    assert rt.get_status()["project_path"] == ""
    fake_op.fail_project_read = True
    assert rt.get_status()["project_path"] is None
    fake_op.fail_project_read = False

    fake_op.pe = None
    assert rt.get_status()["active_folder"] == "/ResultsFallback"
    assert any("del -vs __omcp_pwd$;" in c for c in fake_op.commands)

    res = rt.run_labtalk('type "captured_line";', capture_log=True, read_only=True)
    assert res["ok"] is True
    assert res["log"] == "captured_line\r\n"
    assert fake_op._redir == 1
    assert fake_op._z_buf == "previous_z"
    assert not any("doc -s" in c for c in fake_op.commands)

    fake_op.fail_on_user_script = True
    with pytest.raises(RuntimeError, match="Origin LabTalk exception"):
        rt.run_labtalk("BOOM_SCRIPT;", capture_log=True)
    assert fake_op._redir == 1
    assert fake_op._z_buf == "previous_z"


def test_port_bind_ephemeral_fallback_and_fatal_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ephemeral port fallback on 10013; fatal bind or handshake failure cleans up (M4)."""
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
        assert info["port"] == server.port > 0
        assert server.port != 47631
        assert OriginBridgeClient(handshake_path=hs_path).heartbeat().alive is True
    finally:
        server.stop()

    # M4 regression: write_handshake_atomic failure closes socket, stops dispatcher, resets state.
    hs_fail_path = tmp_path / "bridge_fail.json"
    disp_hs = ThreadPumpDispatcher(tick_interval_s=0.01)
    disp_hs_stopped = False
    orig_hs_stop = disp_hs.stop

    def _tracked_hs_stop() -> None:
        nonlocal disp_hs_stopped
        disp_hs_stopped = True
        orig_hs_stop()

    monkeypatch.setattr(socket.socket, "bind", orig_bind)
    monkeypatch.setattr(disp_hs, "stop", _tracked_hs_stop)

    def _fail_write(_path: Path, _payload: dict[str, Any]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(bridge_server_mod, "write_handshake_atomic", _fail_write)
    s_hs = OriginBridgeServer(
        runtime=runtime,
        dispatcher=disp_hs,
        port=0,
        handshake_path=hs_fail_path,
    )
    with pytest.raises(OSError, match="disk full"):
        s_hs.start()
    assert disp_hs_stopped is True
    assert s_hs.is_running is False
    assert s_hs._server_sock is None

    # Fatal bind failure stops dispatcher cleanly.
    disp_fail = ThreadPumpDispatcher(tick_interval_s=0.01)
    stop_called = False
    orig_stop = disp_fail.stop

    def _tracked_stop() -> None:
        nonlocal stop_called
        stop_called = True
        orig_stop()

    monkeypatch.setattr(disp_fail, "stop", _tracked_stop)
    monkeypatch.setattr(
        socket.socket,
        "bind",
        lambda _s, _a: (_ for _ in ()).throw(PermissionError(13, "Fatal bind failure")),
    )
    s_fail = OriginBridgeServer(
        runtime=runtime,
        dispatcher=disp_fail,
        port=47631,
        handshake_path=tmp_path / "bridge_fatal.json",
    )
    with pytest.raises(PermissionError, match="Fatal bind failure"):
        s_fail.start()
    assert stop_called is True
    assert not (tmp_path / "bridge_fatal.json").exists()


def test_embedded_runtime_error_capture_and_redirection_guard() -> None:
    """old_redir failure never sticks type.redirection at 2048; exceptions keep %Z/window/ms."""

    class _FakeOp:
        def __init__(
            self,
            *,
            fail_redir_read: bool = False,
            fail_z_read: bool = False,
            raise_on_exec: bool = False,
        ) -> None:
            self.fail_redir_read = fail_redir_read
            self.fail_z_read = fail_z_read
            self.raise_on_exec = raise_on_exec
            self.redir = 1
            self.z = "prior"
            self.z_writes: list[str] = []
            self.redir_writes: list[int] = []

        def lt_int(self, expr: str) -> int:
            if expr == "type.redirection" and self.fail_redir_read:
                raise RuntimeError("cannot read type.redirection")
            return self.redir

        def get_lt_str(self, name: str) -> str:
            if name == "%Z":
                if self.fail_z_read:
                    raise RuntimeError("cannot read %Z")
                return self.z
            if name == "%H":
                return "Book24"
            return ""

        def set_lt_str(self, name: str, val: str) -> None:
            if name == "%Z":
                self.z = val
                self.z_writes.append(val)

        def lt_exec(self, script: str) -> bool:
            if "type.redirection = " in script:
                val = int(script.split("type.redirection = ", 1)[1].split(";", 1)[0])
                self.redir = val
                self.redir_writes.append(val)
                return True
            if script.strip() == '%Z = "";':
                self.z = ""
                return True
            # Only redirect `type` output into %Z when type.redirection == 2048.
            if self.redir == 2048:
                self.z = "partial log before crash"
            if self.raise_on_exec:
                raise RuntimeError("Origin C fault")
            return True

    # Case 1: lt_int("type.redirection") fails -> never writes 2048 and never wipes %Z!
    op_no_redir = _FakeOp(fail_redir_read=True, raise_on_exec=False)
    rt1 = EmbeddedOriginRuntime(op_module=op_no_redir)
    res1 = rt1.run_labtalk('type "hello";', capture_log=True)
    assert res1["ok"] is True
    assert 2048 not in op_no_redir.redir_writes
    assert op_no_redir.z == "prior"
    assert op_no_redir.z_writes == []

    # Case 1b: %Z read fails -> restores redirection, does not overwrite %Z with "".
    op_no_z = _FakeOp(fail_z_read=True)
    rt_no_z = EmbeddedOriginRuntime(op_module=op_no_z)
    rt_no_z.run_labtalk('type "hello";', capture_log=True)
    assert op_no_z.redir_writes == [2048, 1]
    assert op_no_z.z_writes == []

    # Case 2: op.lt_exec() raises -> preserves %Z log, active_window, elapsed_ms, and restores.
    op_boom = _FakeOp(fail_redir_read=False, raise_on_exec=True)
    rt2 = EmbeddedOriginRuntime(op_module=op_boom)
    with pytest.raises(RuntimeError, match="Origin C fault") as exc_info:
        rt2.run_labtalk('type "partial";', capture_log=True)
    assert exc_info.value.log == "partial log before crash"  # type: ignore[attr-defined]
    assert exc_info.value.active_window == "Book24"  # type: ignore[attr-defined]
    assert isinstance(exc_info.value.elapsed_ms, float)  # type: ignore[attr-defined]
    assert op_boom.redir_writes == [2048, 1]
    assert op_boom.z == "prior"

    # Server propagates those preserved details in LABTALK_RUNTIME_ERROR.
    from origin_mcp.bridge.wire import WireError

    disp_err = ThreadPumpDispatcher(tick_interval_s=0.01)
    disp_err.start()
    try:
        srv = OriginBridgeServer(
            runtime=rt2,
            dispatcher=disp_err,
            port=0,
        )
        with pytest.raises(WireError) as wire_err:
            srv._dispatch_request(
                {
                    "protocol_version": PROTOCOL_VERSION,
                    "request_id": "r-err",
                    "token": srv.token,
                    "method": "run_labtalk",
                    "params": {"script": 'type "partial";', "capture_log": True},
                },
                "r-err",
            )
    finally:
        disp_err.stop()
    assert wire_err.value.code == "LABTALK_RUNTIME_ERROR"
    assert wire_err.value.details["log"] == "partial log before crash"
    assert wire_err.value.details["active_window"] == "Book24"
    assert isinstance(wire_err.value.details["elapsed_ms"], float)


def test_embedded_runtime_write_worksheet_in_place_and_tail_policy() -> None:
    """EmbeddedOriginRuntime.write_worksheet writes in-place via originpro and handles tails."""
    import math

    class _FakeCol:
        def __init__(self, values: list[Any], lname: str = "") -> None:
            self.values = list(values)
            self.lname = lname
            self.units = ""
            self.comments = ""
            self.fmt = 0

        def SetData(self, data: list[Any], start: int = 0) -> None:
            # Matches verified Origin 2027 CPyColumn.SetData per DataFormat:
            # DF_TEXT (1) / DF_TEXT_NUMERIC (9) truncate; DF_DOUBLE (0) preserves tail.
            end = start + len(data)
            if self.fmt in (1, 9):
                prefix = list(self.values[:start])
                if len(prefix) < start:
                    prefix.extend([math.nan] * (start - len(prefix)))
                self.values = prefix + list(data)
                return
            if len(self.values) < end:
                self.values.extend([math.nan] * (end - len(self.values)))
            for i, v in enumerate(data):
                self.values[start + i] = v

        def GetUpperBound(self) -> int:
            return len(self.values) - 1

        def SetUpperBound(self, ub: int) -> None:
            if ub < 0:
                self.values = []
            else:
                self.values = self.values[: ub + 1]

        def GetDataFormat(self) -> int:
            return self.fmt

        def GetData(self, nstart: int = 0, nend: int = -1) -> list[Any]:
            return self.values[nstart:] if nend < 0 else self.values[nstart : nend + 1]

        def SetLongName(self, v: str) -> None:
            self.lname = v

        def SetUnits(self, v: str) -> None:
            self.units = v

        def SetComments(self, v: str) -> None:
            self.comments = v

        def GetLongName(self) -> str:
            return self.lname

        def GetUnits(self) -> str:
            return self.units

        def GetComments(self) -> str:
            return self.comments

    class _FakeWksObj:
        def __init__(self, name: str, cols: list[_FakeCol]) -> None:
            self._name = name
            self._cols = cols
            self.designations: dict[int, str] = {}

        def GetName(self) -> str:
            return self._name

        @property
        def Cols(self) -> int:
            return len(self._cols)

        @Cols.setter
        def Cols(self, n: int) -> None:
            while len(self._cols) < n:
                self._cols.append(_FakeCol([]))

        def __getitem__(self, idx: int) -> _FakeCol:
            return self._cols[idx]

        def SetColDesignations(self, axis: str, _rep: int, c1: int, c2: int) -> None:
            for c in range(c1, c2 + 1):
                self.designations[c] = axis

    class _FakeWks:
        def __init__(self, obj: _FakeWksObj) -> None:
            self.obj = obj

        @property
        def cols(self) -> int:
            return self.obj.Cols

        @cols.setter
        def cols(self, n: int) -> None:
            self.obj.Cols = n

        @property
        def rows(self) -> int:
            max_r = 0
            for c in self.obj._cols:
                for i in range(len(c.values) - 1, -1, -1):
                    v = c.values[i]
                    if v is not None and v != "" and not (isinstance(v, float) and math.isnan(v)):
                        max_r = max(max_r, i + 1)
                        break
            return max_r

        def _cgetdata(self, colobj: _FakeCol, nstart: int = 0, nend: int = -1) -> list[Any]:
            return colobj.GetData(nstart, nend)

        def cell(self, row: int, col: int) -> str:
            return str(self.obj[col].values[row])

        def get_int(self, _name: str) -> int:
            return 1

    class _FakeLayers:
        def __init__(self, items: list[_FakeWksObj]) -> None:
            self._items = items

        def GetCount(self) -> int:
            return len(self._items)

        def __call__(self, i: int) -> _FakeWksObj:
            return self._items[i]

    class _FakeBook:
        def __init__(self, name: str, sheets: list[_FakeWksObj]) -> None:
            self.name = name
            self.obj = type(
                "_Obj", (), {"Layers": _FakeLayers(sheets), "GetName": lambda _: name}
            )()
            self._sheets = sheets

        def __getitem__(self, idx: int) -> _FakeWks:
            return _FakeWks(self._sheets[idx])

    col_a = _FakeCol([1.0, 2.0, 3.0, 4.0, 5.0], "X")
    col_b = _FakeCol([10.0, 20.0, 30.0, 40.0, 50.0], "Y")
    col_c = _FakeCol(["old1", "old2"], "TextCol")
    col_c.fmt = 1  # DF_TEXT
    col_d = _FakeCol([9.0, 9.0, 9.0, 9.0, 9.0], "Keep")
    sheet = _FakeWksObj("Raw", [col_a, col_b, col_c, col_d])
    book = _FakeBook("Book24", [sheet])
    fake_op = type(
        "_Op",
        (),
        {
            "find_book": staticmethod(lambda kind, name: book if name == "Book24" else None),
            "po": type("_Po", (), {"DF_TEXT": 1})(),
        },
    )()

    rt = EmbeddedOriginRuntime(op_module=fake_op)
    # Direct RPC callers cannot pass bool values either (M1).
    with pytest.raises(ValueError, match="Boolean"):
        rt.write_worksheet(book_name="Book24", columns=[{"index": 1, "values": [True]}])
    with pytest.raises(ValueError, match="boolean"):
        rt.write_worksheet(book_name="Book24", columns=[{"index": True, "values": [1.0]}])

    out = rt.write_worksheet(
        book_name="Book24",
        sheet_name="Raw",
        columns=[
            {"index": 1, "values": [100.0, 200.0], "designation": "X"},
            {"index": 2, "values": [1.5, None], "units": "eV"},
            {"index": 3, "values": [None, None]},
        ],
        tail_policy="clear_target_cols",
    )
    assert out["sheet_name"] == "Raw"
    assert out["rows_written"] == 2
    assert out["endpoint_samples"][0] == {"index": 1, "first": 100.0, "mid": 100.0, "last": 200.0}
    assert out["endpoint_samples"][1] == {"index": 2, "first": 1.5, "mid": 1.5, "last": None}
    assert out["endpoint_samples"][2] == {"index": 3, "first": None, "mid": None, "last": None}
    # Existing DF_TEXT column + all-None payload writes "" instead of math.nan (M2).
    assert col_c.values == ["", ""]
    # clear_target_cols truncates target columns only (no trailing NaN); col D stays intact.
    assert col_a.values == [100.0, 200.0]
    assert math.isnan(col_b.values[1]) and len(col_b.values) == 2
    assert col_d.values == [9.0, 9.0, 9.0, 9.0, 9.0]
    assert col_b.units == "eV"
    assert sheet.designations[0] == "X"

    # preserve_tail merges existing rows after start + len(data) even on truncating DF_TEXT_NUMERIC.
    col_d.fmt = 9
    rt.write_worksheet(
        book_name="Book24",
        sheet_name="Raw",
        start_row=2,
        columns=[{"index": 4, "values": [99.0]}],
        tail_policy="preserve_tail",
    )
    assert col_d.values == [9.0, 99.0, 9.0, 9.0, 9.0]
