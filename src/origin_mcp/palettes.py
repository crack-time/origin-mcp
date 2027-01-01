"""Resolve Origin's PAL files and generate deterministic three-stop RIFF palettes."""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import struct
import tempfile
from pathlib import Path, PureWindowsPath

from origin_mcp.paths import to_local_path
from origin_mcp.protocol import ErrorCode, OriginMCPError

_RGB = re.compile(r"#?[0-9A-Fa-f]{6}")


def diverging_palette(stops: tuple[str, str, str], midpoint: float) -> bytes:
    """Generate Origin's 256-entry RIFF PAL with a zeroed four-byte trailer."""
    colors = []
    for stop in stops:
        if not _RGB.fullmatch(stop):
            raise OriginMCPError(ErrorCode.INVALID_REQUEST, f"Invalid palette RGB stop {stop!r}.")
        colors.append(bytes.fromhex(stop.lstrip("#")))
    middle = max(1, min(254, round(midpoint * 255)))
    payload = bytearray(
        struct.pack("<4sI4s4sIHH", b"RIFF", 1044, b"PAL ", b"data", 1032, 0x300, 256)
    )
    for first, last, start, end in (
        (0, middle, colors[0], colors[1]),
        (middle, 255, colors[1], colors[2]),
    ):
        # The middle sample appears once and is exactly the requested RGB.
        for index in range(first + (first != 0), last + 1):
            weight = (index - first) / (last - first)
            payload.extend(round(a + (b - a) * weight) for a, b in zip(start, end, strict=True))
            payload.append(0)
    return bytes(payload) + bytes(4)


def _palette_path(value: str) -> PureWindowsPath:
    path = PureWindowsPath(value)
    if (
        any(char in value for char in '"%$*?<>|')
        or any(ord(char) < 32 for char in value)
        or ".." in path.parts
        or any(":" in part for part in path.parts if part != path.anchor)
        or path.suffix.casefold() != ".pal"
        or (not path.is_absolute() and (len(path.parts) != 1 or path.anchor))
    ):
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "Provide a .pal filename or an absolute Windows .pal path.",
            details={"palette": value},
        )
    return path


def resolve_palette(value: str, user_files: str, program: str) -> str:
    path = _palette_path(value)
    candidates = (
        (path,)
        if path.is_absolute()
        else tuple(PureWindowsPath(root) / "Palettes" / path for root in (user_files, program))
    )
    for candidate in candidates:
        if to_local_path(str(candidate)).is_file():
            return str(candidate)
    raise OriginMCPError(
        ErrorCode.INVALID_REQUEST,
        f"Origin palette {value!r} was not found.",
        details={"checked_paths": [str(candidate) for candidate in candidates]},
    )


def store_palette(payload: bytes, user_files: str) -> str:
    digest = hashlib.sha256(payload).hexdigest()
    path = _palette_path(str(PureWindowsPath(user_files) / "Palettes" / f"origin_mcp_{digest}.pal"))
    local = to_local_path(str(path))
    temp: Path | None = None
    try:
        local.parent.mkdir(parents=True, exist_ok=True)
        if local.exists():
            if local.read_bytes() != payload:
                raise OSError("A different file occupies the generated palette path")
        else:
            with tempfile.NamedTemporaryFile(
                dir=local.parent, prefix=".origin_mcp_", delete=False
            ) as f:
                temp = Path(f.name)
                f.write(payload)
            # Concurrent requests with identical bytes use the same path and atomic replacement.
            os.replace(temp, local)
    except OSError as exc:
        raise OriginMCPError(
            ErrorCode.PATH_STAGING_ERROR,
            "Cannot store the generated palette in the target Origin User Files Folder.",
            details={"palette_path": str(path), "reason": str(exc)},
        ) from exc
    finally:
        if temp is not None:
            with contextlib.suppress(OSError):
                temp.unlink(missing_ok=True)
    return str(path)
