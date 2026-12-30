"""Opt-in Origin user-profile event registration (installer side only).

Keep Origin's own OEvents.ogs and unrelated Origin.ini settings untouched.
The separate handler runs in each Origin process on the Origin UI thread.
"""

from __future__ import annotations

import codecs
import contextlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from origin_mcp.bridge.wire import replace_file_with_retry
from origin_mcp.protocol import ErrorCode, OriginMCPError

EVENT_NAME = "OriginMCPBridgeAutoStart"
EVENT_FILE = EVENT_NAME + ".ogs"
_EVENT_BYTES = (
    "// Managed by origin-mcp; do not edit.\r\n"
    "[AfterCompileSystem]\r\n"
    "if (%1 == 1) {\r\n"
    '    queue -p "run.section(%YOriginMCPBridgeAutoStart.ogs,StartBridge);";\r\n'
    "}\r\n"
    "\r\n"
    "[StartBridge]\r\n"
    'string __omcp_start$ = "%@AOrigin MCP Bridge\\autostart_bridge.py";\r\n'
    'if (__omcp_start.IsFile()) { run -pyf "%(__omcp_start$)"; }\r\n'
).encode("ascii")
_SECTION = re.compile(r"^\s*\[([^]]+)\]\s*(?:;.*)?$")
_OGS_KEY = re.compile(r"^\s*Ogs(\d+)\s*=\s*([^;\r\n]*)(?:;.*)?$", re.IGNORECASE)


def _error(message: str, path: Path) -> OriginMCPError:
    return OriginMCPError(
        ErrorCode.PATH_STAGING_ERROR,
        message,
        details={"path": str(path)},
        hint="Verify the User Files Folder (%Y). If files are locked or changed by Origin, "
        "leave open projects intact and retry when the user has closed Origin.",
    )


def _decode_ini(data: bytes) -> tuple[str, str, bytes]:
    """Round-trip Origin's UTF-16LE BOM and legacy single-byte INI files."""
    for bom, encoding in (
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
        (codecs.BOM_UTF8, "utf-8"),
    ):
        if data.startswith(bom):
            return data[len(bom) :].decode(encoding), encoding, bom
    if b"\0" in data:
        raise ValueError("Unknown Origin.ini encoding")
    # Latin-1 gives an exact reversible mapping of arbitrary ANSI/UTF-8 bytes.
    return data.decode("latin-1"), "latin-1", b""


def _edit_config(data: bytes, *, enabled: bool) -> bytes:
    text, encoding, bom = _decode_ini(data)
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in text else "\n"
    starts = [
        i
        for i, line in enumerate(lines)
        if (m := _SECTION.fullmatch(line.rstrip("\r\n"))) and m[1].strip().lower() == "config"
    ]
    if len(starts) != 1:
        raise ValueError("Origin.ini must contain exactly one [Config] section")
    start = starts[0] + 1
    end = next(
        (i for i in range(start, len(lines)) if _SECTION.fullmatch(lines[i].rstrip("\r\n"))),
        len(lines),
    )
    managed: list[int] = []
    used: set[int] = set()
    for i in range(start, end):
        match = _OGS_KEY.fullmatch(lines[i].rstrip("\r\n"))
        if not match:
            continue
        value = match[2].strip().strip('"').lower()
        if value in (EVENT_NAME.lower(), EVENT_FILE.lower()):
            managed.append(i)
        else:
            used.add(int(match[1]))
    if enabled and len(managed) == 1:
        return data
    for idx in reversed(managed):
        del lines[idx]
    if enabled:
        slot = next(i for i in range(1, len(used) + 2) if i not in used)
        # Insert directly after the section heading, preserving comments and
        # the other OgsN entries exactly (including disabled Ogs1/Ogs2).
        if not lines[start - 1].endswith(("\r", "\n")):
            lines[start - 1] += newline
        lines.insert(start, f"Ogs{slot} = {EVENT_NAME}{newline}")
    return bom + "".join(lines).encode(encoding)


def _atomic_write(path: Path, data: bytes, *, retry: bool = True) -> None:
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=path.parent)
    tmp = Path(temp)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if retry:
            replace_file_with_retry(tmp, path)
        else:
            os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


@dataclass(frozen=True)
class AutostartPlan:
    ini: Path
    event: Path
    original_ini: bytes
    updated_ini: bytes
    original_event: bytes | None
    enabled: bool

    def apply(self) -> bool:
        """Apply registration; return whether the event file remains after revocation."""
        # Revocation depends only on the INI. The handler may be unreadable,
        # locked by Origin, deleted, or modified; none of those blocks opt-out.
        if not self.enabled:
            try:
                if self.ini.read_bytes() != self.original_ini:
                    raise _error(
                        "Origin startup configuration changed; refusing to overwrite", self.ini
                    )
                if self.updated_ini != self.original_ini:
                    # Do not replay a stale INI after a sharing violation:
                    # another process may have written new startup events.
                    # Fail and let an explicit retry read the latest INI.
                    _atomic_write(self.ini, self.updated_ini, retry=False)
            except OSError as exc:
                raise _error(
                    f"Could not revoke Origin startup registration: {exc}", self.ini
                ) from exc
            # Only after successful unregistration, attempt conservative cleanup.
            return _cleanup_revoked_event(self.event)

        try:
            current_event = self.event.read_bytes() if self.event.exists() else None
            if self.ini.read_bytes() != self.original_ini or current_event != self.original_event:
                raise _error(
                    "Origin startup configuration changed; refusing to overwrite", self.ini
                )
            if self.original_event != _EVENT_BYTES:
                _atomic_write(self.event, _EVENT_BYTES)
            try:
                if self.updated_ini != self.original_ini:
                    # As for revocation, never replay an INI snapshot after a
                    # sharing violation. An explicit retry reads the latest INI.
                    _atomic_write(self.ini, self.updated_ini, retry=False)
            except BaseException:
                if self.original_event is None:
                    with contextlib.suppress(OSError):
                        self.event.unlink(missing_ok=True)
                raise
            return self.event.exists()
        except OSError as exc:
            raise _error(f"Could not update Origin startup registration: {exc}", self.ini) from exc


def _cleanup_revoked_event(event: Path) -> bool:
    """Delete only the known managed handler; report locked/unverified files as retained."""
    try:
        if event.is_symlink():
            return True
        content = event.read_bytes()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if content != _EVENT_BYTES:
        return True
    try:
        event.unlink()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def prepare_autostart(user_files: Path, *, enabled: bool) -> AutostartPlan:
    """Validate a concrete Origin User Files Folder before replacing any App files."""
    ini = user_files / "Origin.ini"
    event = user_files / EVENT_FILE
    if not ini.is_file():
        raise _error("Origin.ini was not found in the supplied User Files Folder", ini)
    try:
        original_ini = ini.read_bytes()
        original_event = event.read_bytes() if enabled and event.exists() else None
        if original_event is not None and original_event != _EVENT_BYTES:
            raise _error("Existing startup handler is not the managed origin-mcp file", event)
        updated_ini = _edit_config(original_ini, enabled=enabled)
    except (OSError, UnicodeError, ValueError) as exc:
        raise _error(f"Could not read Origin startup configuration: {exc}", ini) from exc
    return AutostartPlan(ini, event, original_ini, updated_ini, original_event, enabled)
