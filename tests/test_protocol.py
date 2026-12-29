"""Unit tests for framing, partial reads, oversized payloads, auth, errors, and handshake."""

from __future__ import annotations

import json
import socket
import struct
from pathlib import Path
from typing import Any

import pytest

from origin_mcp.protocol import (
    PROTOCOL_VERSION,
    ErrorCode,
    HandshakeInfo,
    OriginMCPError,
    decode_frame_header,
    encode_frame,
    generate_token,
    read_handshake,
    recv_frame,
    send_frame,
    verify_token,
    write_handshake_atomic,
)


class _ChunkedSocket:
    """Fake socket yielding at most *chunk_size* bytes per recv() to test partial TCP reads."""

    def __init__(self, data: bytes, chunk_size: int = 3) -> None:
        self._buf = memoryview(data)
        self._pos = 0
        self._chunk_size = chunk_size

    def recv(self, nbytes: int) -> bytes:
        if self._pos >= len(self._buf):
            return b""
        take = min(nbytes, self._chunk_size, len(self._buf) - self._pos)
        out = bytes(self._buf[self._pos : self._pos + take])
        self._pos += take
        return out


def test_wire_framing_partial_reads_and_rejection() -> None:
    s1, s2 = socket.socketpair()
    try:
        payload: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "method": "run_labtalk",
            "params": {"script": 'type "电输运 αβγ";'},
        }
        send_frame(s1, payload)
        assert recv_frame(s2) == payload
    finally:
        s1.close()
        s2.close()

    partial_payload = {"hello": "world", "numbers": [1, 2, 3, 4], "unicode": "石墨烯"}
    raw = encode_frame(partial_payload)
    assert recv_frame(_ChunkedSocket(raw, chunk_size=2)) == partial_payload  # type: ignore[arg-type]

    with pytest.raises(OriginMCPError) as exc_info:
        encode_frame({"data": "x" * 200}, max_bytes=64)
    assert exc_info.value.code == ErrorCode.INVALID_REQUEST

    for bad_hdr in (struct.pack(">I", 1024), struct.pack(">I", 0)):
        with pytest.raises(OriginMCPError) as hdr_exc:
            decode_frame_header(bad_hdr, max_bytes=256)
        assert hdr_exc.value.code == ErrorCode.INVALID_REQUEST

    bad_utf8 = struct.pack(">I", 2) + b"\xff\xfe"
    with pytest.raises(OriginMCPError) as exc1:
        recv_frame(_ChunkedSocket(bad_utf8, chunk_size=1))  # type: ignore[arg-type]
    assert exc1.value.code == ErrorCode.INVALID_REQUEST

    list_payload = b"[1, 2, 3]"
    framed_list = struct.pack(">I", len(list_payload)) + list_payload
    with pytest.raises(OriginMCPError) as exc2:
        recv_frame(_ChunkedSocket(framed_list, chunk_size=4))  # type: ignore[arg-type]
    assert exc2.value.code == ErrorCode.INVALID_REQUEST

    with pytest.raises(ConnectionError):
        recv_frame(_ChunkedSocket(encode_frame({"k": "v"})[:-2], chunk_size=2))  # type: ignore[arg-type]


def test_auth_token_and_error_serialization() -> None:
    tok1 = generate_token()
    tok2 = generate_token()
    assert len(tok1) == 64
    assert tok1 != tok2
    assert verify_token(tok1, tok1) is True
    assert verify_token(tok1, tok2) is False
    assert verify_token("", tok1) is False
    assert verify_token(tok1, "") is False

    err = OriginMCPError(
        ErrorCode.ORIGIN_UI_BLOCKED,
        "Modal dialog is blocking Origin.",
        details={"dialog": "Save Changes?"},
        hint="Dismiss the dialog in Origin.",
    )
    rebuilt = OriginMCPError.from_dict(err.to_dict())
    assert rebuilt.code == ErrorCode.ORIGIN_UI_BLOCKED
    assert rebuilt.message == err.message
    assert rebuilt.details == {"dialog": "Save Changes?"}
    assert rebuilt.hint == "Dismiss the dialog in Origin."

    fallback = OriginMCPError.from_dict({"code": "NON_EXISTENT", "message": "oops"})
    assert fallback.code == ErrorCode.INTERNAL_ERROR


def test_handshake_atomic_io_and_validation(tmp_path: Path) -> None:
    hs_path = tmp_path / "nested" / "bridge.json"
    info = HandshakeInfo(
        protocol_version=PROTOCOL_VERSION,
        host="127.0.0.1",
        port=47631,
        token=generate_token(),
        pid=12345,
        origin_version="10.40",
        started_at="2026-12-29T00:00:00+00:00",
    )
    write_handshake_atomic(hs_path, info)
    assert list(hs_path.parent.iterdir()) == [hs_path]
    assert read_handshake(hs_path) == info

    with pytest.raises(OriginMCPError) as missing_exc:
        read_handshake(tmp_path / "does_not_exist.json")
    assert missing_exc.value.code == ErrorCode.BRIDGE_UNREACHABLE

    # M2 regression: non-UTF-8 corrupt handshake raises BRIDGE_UNREACHABLE, never UnicodeDecodeError
    corrupt_path = tmp_path / "corrupt.json"
    corrupt_path.write_bytes(b"\xff\xfe\x00\x01corrupt")
    with pytest.raises(OriginMCPError) as corrupt_exc:
        read_handshake(corrupt_path)
    assert corrupt_exc.value.code == ErrorCode.BRIDGE_UNREACHABLE

    bad_ver_path = tmp_path / "bad_ver.json"
    bad_ver_path.write_text(
        json.dumps(
            {
                "protocol_version": 999,
                "host": "127.0.0.1",
                "port": 47631,
                "token": "a" * 64,
                "pid": 1,
                "origin_version": "10.40",
                "started_at": "2026-12-29T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(OriginMCPError) as ver_exc:
        read_handshake(bad_ver_path)
    assert ver_exc.value.code == ErrorCode.INVALID_REQUEST
