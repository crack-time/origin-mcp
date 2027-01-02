"""Resilient multi-instance TCP bridge client with discovery, stale pruning, and safe routing."""

from __future__ import annotations

import contextlib
import errno
import json
import ntpath
import re
import socket
import threading
import time
import uuid
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, ValidationError

from origin_mcp.bridge.wire import REQUIRED_METHODS
from origin_mcp.paths import (
    default_handshake_path,
    default_instances_dir,
    explicit_handshake_path,
)
from origin_mcp.protocol import (
    PROTOCOL_VERSION,
    BridgeRequest,
    BridgeResponse,
    ErrorCode,
    HandshakeInfo,
    OriginMCPError,
    protocol_mismatch,
    read_handshake,
    recv_frame,
    send_frame,
    update_required,
)

_WSAECONNREFUSED = 10061
_CORRUPT_PRUNE_MIN_AGE_S = 1.0
_TMP_PRUNE_MIN_AGE_S = 60.0
_WSL_DRIVE_PREFIX_RE = re.compile(r"^/mnt/(?P<drive>[A-Za-z])(?:/(?P<rest>.*))?$")


class HeartbeatResult(BaseModel):
    """Structured result returned immediately by the bridge IO thread."""

    model_config = ConfigDict(extra="allow")

    alive: bool
    instance_id: str | None = None
    pid: int
    uptime_s: float
    origin_version: str = "unknown"
    bridge_version: str = "0.1.0"
    methods: list[str] | None = None
    project_guard: bool = False
    last_project_path: str = ""
    window_title: str = ""
    active_window: str = ""
    dispatcher_kind: str = "unknown"
    queue_depth: int = 0
    ui_busy: bool = False
    ui_busy_duration_s: float = 0.0
    ui_blocked: bool = False
    modal_dialog_title: str | None = None
    last_ui_tick_age_s: float = 0.0


def extract_project_name(project_path: str = "", *, window_title: str = "") -> str:
    """Return the concise ``.opju`` filename or ``'(untitled)'`` for an Origin instance."""
    cleaned = project_path.strip().rstrip("\\/")
    if cleaned:
        base = ntpath.basename(cleaned)
        if base and base.lower() not in {"untitled", "untitled.opju", "untitled.opj"}:
            return base
    title = window_title.strip()
    if " - " in title:
        tail = title.split(" - ", 1)[1].strip()
        if tail.endswith(" *"):
            tail = tail[:-2].strip()
        if tail:
            candidate = ntpath.basename(tail.rstrip("\\/"))
            if candidate and candidate.lower() not in {
                "untitled",
                "untitled.opju",
                "untitled.opj",
            }:
                return candidate
    return "(untitled)"


def _normalize_match_path(raw: str) -> str:
    """Normalize Windows or WSL paths into a lowercase forward-slash comparison form."""
    text = raw.strip()
    if not text:
        return ""
    wsl_match = _WSL_DRIVE_PREFIX_RE.match(text)
    if wsl_match is not None:
        drive = wsl_match.group("drive").lower()
        rest = (wsl_match.group("rest") or "").replace("\\", "/").lstrip("/").lower()
        return f"{drive}:/{rest}".rstrip("/") if rest else f"{drive}:"
    return text.replace("\\", "/").rstrip("/").lower()


def _strip_project_ext(name: str) -> str:
    lower = name.lower()
    if lower.endswith(".opju"):
        return name[:-5]
    if lower.endswith(".opj"):
        return name[:-4]
    return name


def _is_connection_refused(exc: OSError) -> bool:
    if isinstance(exc, ConnectionRefusedError):
        return True
    err_no = getattr(exc, "errno", None)
    win_err = getattr(exc, "winerror", None)
    return err_no == errno.ECONNREFUSED or win_err == _WSAECONNREFUSED


def _safe_unlink_if_unchanged(
    path: Path,
    *,
    expected_mtime_ns: int,
    expected_size: int,
) -> bool:
    """Unlink *path* ONLY if its ``(st_mtime_ns, st_size)`` still matches the probed snapshot."""
    try:
        st = path.stat()
    except OSError:
        return False
    if st.st_mtime_ns != expected_mtime_ns or st.st_size != expected_size:
        return False
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def _prune_stale_tmp_files(directory: Path, *, max_age_s: float = _TMP_PRUNE_MIN_AGE_S) -> None:
    """Remove orphaned ``.bridge-*.tmp`` files older than *max_age_s*."""
    now = time.time()
    with contextlib.suppress(OSError):
        if not directory.is_dir():
            return
        for candidate in directory.glob(".bridge-*.tmp"):
            with contextlib.suppress(OSError):
                st = candidate.stat()
                if now - st.st_mtime >= max_age_s:
                    _safe_unlink_if_unchanged(
                        candidate,
                        expected_mtime_ns=st.st_mtime_ns,
                        expected_size=st.st_size,
                    )


@dataclass(frozen=True)
class BridgeCandidate:
    handshake: HandshakeInfo
    handshake_path: Path

    @property
    def instance_id(self) -> str:
        return self.handshake.resolved_instance_id

    @property
    def pid(self) -> int:
        return self.handshake.pid

    @property
    def port(self) -> int:
        return self.handshake.port

    @property
    def host(self) -> str:
        return self.handshake.host

    @property
    def project_path(self) -> str:
        return self.handshake.initial_project_path

    @property
    def project_name(self) -> str:
        return extract_project_name(self.project_path)

    def to_brief_dict(self, *, is_selected: bool = False) -> dict[str, Any]:
        return {
            "instance_id": self.instance_id,
            "pid": self.pid,
            "port": self.port,
            "host": self.host,
            "origin_version": self.handshake.origin_version,
            "bridge_version": self.handshake.bridge_version,
            "protocol_version": self.handshake.protocol_version,
            "project_path": self.project_path,
            "project_name": self.project_name,
            "project_verified": False,
            "connection_verified": False,
            "compatible": None,
            "ui_healthy": False,
            "is_selected": is_selected,
            "handshake_path": str(self.handshake_path),
        }


@dataclass(frozen=True)
class UnavailableBridge(BridgeCandidate):
    error: OriginMCPError

    def to_brief_dict(self, *, is_selected: bool = False) -> dict[str, Any]:
        return {
            **super().to_brief_dict(is_selected=is_selected),
            "error": self.error.to_dict(),
        }


@dataclass(frozen=True)
class IncompatibleBridge(UnavailableBridge):
    """A protocol mismatch prevented authentication and live project readback."""

    def to_brief_dict(self, *, is_selected: bool = False) -> dict[str, Any]:
        return {
            **super().to_brief_dict(is_selected=is_selected),
            "protocol_version": self.error.details["bridge_protocol_version"],
            "compatible": False,
        }


@dataclass(frozen=True)
class DiscoveredInstance(BridgeCandidate):
    """Live, authenticated Origin bridge instance discovered from the registry."""

    heartbeat: HeartbeatResult
    status: dict[str, Any] | None = None
    is_legacy: bool = False
    status_error: OriginMCPError | None = None
    expected_project_path: str | None = None

    @property
    def project_verified(self) -> bool:
        return self.status is not None and isinstance(self.status.get("project_path"), str)

    def compatibility_error(self) -> OriginMCPError | None:
        if self.heartbeat.methods is None:
            return update_required(
                f"Origin Bridge {self.instance_id} did not advertise the required RPCs. "
                "Install the Bridge bundled with this MCP release.",
                component="bridge",
                pid=self.pid,
                bridge_version=self.bridge_version,
                unverified_methods=list(REQUIRED_METHODS),
            )
        missing = sorted(set(REQUIRED_METHODS).difference(self.heartbeat.methods))
        if missing:
            return update_required(
                f"Origin Bridge {self.instance_id} lacks required RPCs: "
                f"{', '.join(missing)}. Update is required.",
                component="bridge",
                pid=self.pid,
                bridge_version=self.bridge_version,
                missing_methods=missing,
            )
        if not self.heartbeat.project_guard:
            return update_required(
                "Origin Bridge did not advertise project verification for project selectors.",
                component="bridge",
                pid=self.pid,
                bridge_version=self.bridge_version,
                unverified_capability="project_guard",
            )
        return None

    def require_compatible(self) -> None:
        if error := self.compatibility_error():
            raise error

    def require_status(self) -> None:
        if self.heartbeat.ui_blocked:
            title = self.heartbeat.modal_dialog_title
            modal = f": {title!r}" if title else "."
            raise OriginMCPError(
                ErrorCode.ORIGIN_UI_BLOCKED,
                f"Origin instance {self.instance_id} has a blocked UI{modal}",
                details={
                    "instance_id": self.instance_id,
                    "pid": self.pid,
                    "heartbeat": self.heartbeat.model_dump(mode="json"),
                },
                hint="Dismiss the modal dialog inside Origin, then retry.",
            )
        if self.status_error is not None:
            raise self.status_error
        if not self.project_verified:
            raise OriginMCPError(
                ErrorCode.INTERNAL_ERROR,
                f"Origin instance {self.instance_id} did not return live project status.",
            )
        if self.expected_project_path is not None and (
            _normalize_match_path(self.project_path)
            != _normalize_match_path(self.expected_project_path)
        ):
            raise OriginMCPError(
                ErrorCode.ORIGIN_TARGET_NOT_FOUND,
                f"The selected project is no longer open in Origin {self.instance_id}.",
                details={
                    "expected_project_path": self.expected_project_path,
                    "actual_project_path": self.project_path,
                },
                hint="Reopen the selected project or deliberately select a new target.",
            )

    @property
    def origin_version(self) -> str:
        if self.status and self.status.get("origin_version"):
            return str(self.status["origin_version"])
        return self.heartbeat.origin_version or self.handshake.origin_version

    @property
    def bridge_version(self) -> str:
        return self.heartbeat.bridge_version or self.handshake.bridge_version

    @property
    def project_path(self) -> str:
        if self.status is not None and "project_path" in self.status:
            return str(self.status.get("project_path") or "")
        return self.heartbeat.last_project_path or self.handshake.initial_project_path

    @property
    def project_name(self) -> str:
        if self.project_verified:
            return ntpath.basename(self.project_path) or "(untitled)"
        return extract_project_name(
            self.project_path,
            window_title=self.heartbeat.window_title,
        )

    @property
    def active_window(self) -> str:
        if self.status is not None and "active_window" in self.status:
            return str(self.status.get("active_window") or "")
        return self.heartbeat.active_window

    @property
    def active_folder(self) -> str:
        if self.status is not None:
            return str(self.status.get("active_folder") or "")
        return ""

    @property
    def visible(self) -> bool:
        if self.status is not None:
            return bool(self.status.get("visible", True))
        return True

    def to_brief_dict(self, *, is_selected: bool = False) -> dict[str, Any]:
        """Compact summary used inside structured error payloads and diagnostics."""
        error = self.compatibility_error()
        return {
            **super().to_brief_dict(is_selected=is_selected),
            "origin_version": self.origin_version,
            "bridge_version": self.bridge_version,
            "project_verified": self.project_verified,
            "connection_verified": True,
            "compatible": error is None,
            "error": error.to_dict() if error else None,
            "active_window": self.active_window,
            "active_folder": self.active_folder,
            "visible": self.visible,
            "ui_healthy": not self.heartbeat.ui_blocked,
            "ui_blocked": self.heartbeat.ui_blocked,
            "modal_dialog_title": self.heartbeat.modal_dialog_title,
            "queue_depth": self.heartbeat.queue_depth,
            "uptime_s": self.heartbeat.uptime_s,
            "status_error": self.status_error.to_dict() if self.status_error else None,
        }


@dataclass(frozen=True)
class DiscoveryFailure:
    """Structured reason why a candidate handshake file did not yield a live instance."""

    path: Path
    reason: str
    detail: str = ""
    pid: int | None = None
    port: int | None = None
    candidate: UnavailableBridge | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "path": str(self.path),
            "reason": self.reason,
        }
        if self.detail:
            data["detail"] = self.detail
        if self.pid is not None:
            data["pid"] = self.pid
        if self.port is not None:
            data["port"] = self.port
        if self.candidate is not None:
            data["error"] = self.candidate.error.to_dict()
        return data


@dataclass(frozen=True)
class DiscoveryReport:
    """Result of scanning and probing all Origin bridge handshakes."""

    instances: list[DiscoveredInstance] = field(default_factory=list)
    pruned_files: list[Path] = field(default_factory=list)
    pruned_details: list[DiscoveryFailure] = field(default_factory=list)
    unreachable_files: list[Path] = field(default_factory=list)
    unreachable_details: list[DiscoveryFailure] = field(default_factory=list)

    @property
    def incompatible(self) -> list[IncompatibleBridge]:
        return [
            f.candidate
            for f in self.unreachable_details
            if isinstance(f.candidate, IncompatibleBridge)
        ]

    @property
    def failed_candidates(self) -> list[UnavailableBridge]:
        return [f.candidate for f in self.unreachable_details if f.candidate is not None]

    @property
    def candidates(self) -> list[BridgeCandidate]:
        return [*self.instances, *self.failed_candidates]


def build_no_live_instances_error(
    client: OriginBridgeClient,
    report: DiscoveryReport,
    *,
    hint: str | None = None,
) -> OriginMCPError:
    """Build a consistent, diagnostic ``BRIDGE_UNREACHABLE`` error for empty discovery."""
    effective_hint = hint or (
        "Open Windows Origin 2026/2027 using the registered profile. "
        "Check the installation with origin-mcp doctor."
    )
    details: dict[str, Any] = {
        "instances_dir": str(client.instances_dir),
        "pruned_stale_files": [str(p) for p in report.pruned_files],
        "pruned_stale_details": [failure.to_dict() for failure in report.pruned_details],
        "unreachable_files": [str(p) for p in report.unreachable_files],
        "unreachable_details": [f.to_dict() for f in report.unreachable_details],
    }

    count = len(report.unreachable_details) or len(report.unreachable_files)
    if count > 0:
        reasons = sorted({f.reason for f in report.unreachable_details})
        reason_text = ", ".join(reasons) if reasons else "unreachable"
        if "timeout" in reasons:
            message = (
                f"Found {count} Origin bridge handshake file(s), but heartbeat probe timed out "
                f"({reason_text})."
            )
            effective_hint = hint or (
                "Origin may be busy or slow to respond on its bridge IO thread. Retry in a "
                "moment, or run origin-mcp doctor to inspect unreachable_details."
            )
        else:
            message = (
                f"Found {count} Origin bridge handshake file(s), but none were reachable "
                f"({reason_text})."
            )
    else:
        message = "No live Origin bridge instances found."

    return OriginMCPError(
        ErrorCode.BRIDGE_UNREACHABLE,
        message,
        details=details,
        hint=effective_hint,
    )


_Candidate = TypeVar("_Candidate", bound=BridgeCandidate)


def match_target(
    instances: list[_Candidate],
    target: str,
) -> _Candidate:
    """Match *target* against live *instances* using strict precedence and ambiguity checks."""
    raw = target.strip()
    if not raw:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "Origin target selector cannot be empty.",
        )

    lower = raw.lower()
    available = [inst.to_brief_dict() for inst in instances]

    def _raise_ambiguous(matches: list[_Candidate], reason: str) -> _Candidate:
        raise OriginMCPError(
            ErrorCode.AMBIGUOUS_ORIGIN_TARGET,
            f"Origin target {raw!r} is ambiguous ({reason}).",
            details={
                "target": raw,
                "matched_instances": [m.to_brief_dict() for m in matches],
                "instances": available,
            },
            hint=(
                "Disambiguate using a full project path, 'pid:<PID>', or 'port:<PORT>', "
                "or call origin_status(target='pid:<PID>', select=True)."
            ),
        )

    def _raise_not_found() -> _Candidate:
        raise OriginMCPError(
            ErrorCode.ORIGIN_TARGET_NOT_FOUND,
            f"No live Origin instance matched target {raw!r}.",
            details={"target": raw, "available_instances": available},
            hint=(
                "Call origin_status() to inspect all live Origin instances and pass a matching "
                "project name, full path, 'pid:<PID>', or 'port:<PORT>'."
            ),
        )

    # Tier 1: Explicit pid:<N>
    if lower.startswith("pid:"):
        pid_str = raw[4:].strip()
        if not pid_str.isdigit():
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                f"Invalid PID target selector {raw!r}; expected 'pid:<integer>'.",
                details={"target": raw},
            )
        pid_val = int(pid_str)
        matches = [inst for inst in instances if inst.pid == pid_val]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return _raise_ambiguous(matches, f"multiple instances with pid {pid_val}")
        return _raise_not_found()

    # Tier 2: Explicit port:<N>
    if lower.startswith("port:"):
        port_str = raw[5:].strip()
        if not port_str.isdigit():
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                f"Invalid port target selector {raw!r}; expected 'port:<integer>'.",
                details={"target": raw},
            )
        port_val = int(port_str)
        matches = [inst for inst in instances if inst.port == port_val]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return _raise_ambiguous(matches, f"multiple instances on port {port_val}")
        return _raise_not_found()

    # Tier 3: Bare integer matching PID or port
    if raw.isdigit():
        num = int(raw)
        matches = [inst for inst in instances if inst.pid == num or inst.port == num]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return _raise_ambiguous(matches, "numeric selector matches multiple PIDs/ports")

    # Tier 4: Exact full path (Windows or WSL normalized)
    norm_target = _normalize_match_path(raw)
    if norm_target:
        exact_path_matches = [
            inst
            for inst in instances
            if inst.project_path and _normalize_match_path(inst.project_path) == norm_target
        ]
        if len(exact_path_matches) == 1:
            return exact_path_matches[0]
        if len(exact_path_matches) > 1:
            return _raise_ambiguous(exact_path_matches, "multiple instances have the same path")

    # Tier 5: Exact filename first; only match stem when no explicit .opju/.opj extension is given.
    if "/" not in raw and "\\" not in raw:
        exact_name_matches = [
            inst
            for inst in instances
            if inst.project_name != "(untitled)" and inst.project_name.lower() == lower
        ]
        if len(exact_name_matches) == 1:
            return exact_name_matches[0]
        if len(exact_name_matches) > 1:
            return _raise_ambiguous(
                exact_name_matches,
                f"multiple Origin instances have {raw!r} open in different folders",
            )
        if not lower.endswith((".opju", ".opj")):
            target_stem = _strip_project_ext(raw).lower()
            stem_matches = [
                inst
                for inst in instances
                if inst.project_name != "(untitled)"
                and _strip_project_ext(inst.project_name).lower() == target_stem
            ]
            if len(stem_matches) == 1:
                return stem_matches[0]
            if len(stem_matches) > 1:
                return _raise_ambiguous(
                    stem_matches,
                    f"multiple Origin instances have {raw!r} open in different folders",
                )

    # Tier 6: Unique path suffix match (e.g. 'exp1/test.opju' or 'exp1/test')
    if norm_target:
        suffix_candidates = (
            f"/{norm_target}",
            f"/{norm_target}.opju",
            f"/{norm_target}.opj",
        )
        suffix_matches = [
            inst
            for inst in instances
            if inst.project_path
            and _normalize_match_path(inst.project_path).endswith(suffix_candidates)
        ]
        if len(suffix_matches) == 1:
            return suffix_matches[0]
        if len(suffix_matches) > 1:
            return _raise_ambiguous(suffix_matches, "path suffix matched multiple instances")

    return _raise_not_found()


class OriginBridgeClient:
    """Loopback TCP client for single- or multi-instance Windows Origin 2026/2027 bridges.

    Supports:
    - Per-PID multi-instance discovery (``instances/bridge-*.json`` + legacy ``bridge.json``)
    - Race-safe automatic stale-file pruning when an Origin window exits directly
    - Strict ``AMBIGUOUS_ORIGIN_TARGET`` refusal when 2+ instances are open and ``target``
      is omitted without a session sticky selection (and zero silent fallback on exit)
    - ``for_target(target)`` single-instance pinning across multi-round-trip tools
    - ``BRIDGE_UNREACHABLE`` vs ``ORIGIN_UI_BLOCKED`` vs ``TIMEOUT`` diagnosis
    """

    def __init__(
        self,
        *,
        handshake_path: Path | None = None,
        instances_dir: Path | None = None,
        legacy_handshake_path: Path | None = None,
        pinned_handshake: HandshakeInfo | None = None,
        expected_project_path: str | None = None,
        connect_timeout_s: float = 2.0,
        default_timeout_s: float = 30.0,
        heartbeat_timeout_s: float = 3.0,
        discovery_timeout_s: float = 3.0,
    ) -> None:
        self._explicit_handshake_path = handshake_path
        self._instances_dir = instances_dir
        self._legacy_handshake_path = legacy_handshake_path
        self._pinned_handshake = pinned_handshake
        self._expected_project_path = expected_project_path
        self._connect_timeout_s = connect_timeout_s
        self._default_timeout_s = default_timeout_s
        self._heartbeat_timeout_s = heartbeat_timeout_s
        self._discovery_timeout_s = discovery_timeout_s
        self._selection_lock = threading.Lock()
        self._selection: tuple[int, str, str | None] | None = None

    @property
    def is_pinned_single_file(self) -> bool:
        """Return True when explicitly pinned to one handshake file or resolved instance."""
        if self._pinned_handshake is not None:
            return True
        if self._explicit_handshake_path is not None:
            return True
        return self._instances_dir is None and explicit_handshake_path() is not None

    @property
    def handshake_path(self) -> Path:
        if self._explicit_handshake_path is not None:
            return self._explicit_handshake_path
        return default_handshake_path()

    @property
    def instances_dir(self) -> Path:
        if self._instances_dir is not None:
            return self._instances_dir
        return default_instances_dir()

    @property
    def legacy_handshake_path(self) -> Path:
        if self._legacy_handshake_path is not None:
            return self._legacy_handshake_path
        return default_handshake_path()

    @property
    def selected_target(self) -> str | None:
        """Return the currently pinned session sticky target (``'pid:<N>'``), if any."""
        with self._selection_lock:
            if self._selection is None:
                return None
            return f"pid:{self._selection[0]}"

    def select_instance(self, instance: DiscoveredInstance) -> None:
        """Pin *instance* as this client's session-scoped default target."""
        with self._selection_lock:
            self._selection = (
                instance.pid,
                instance.handshake.token,
                instance.expected_project_path,
            )

    @property
    def selected_project_path(self) -> str | None:
        with self._selection_lock:
            return self._selection[2] if self._selection is not None else None

    def clear_selection(self) -> None:
        """Clear any session-scoped sticky target."""
        with self._selection_lock:
            self._selection = None

    def is_selected(self, instance: BridgeCandidate) -> bool:
        with self._selection_lock:
            return self._selection is not None and self._selection[:2] == (
                instance.pid,
                instance.handshake.token,
            )

    def resolve_selected(
        self,
        instances: Sequence[_Candidate],
    ) -> tuple[_Candidate | None, str | None, str | None]:
        """Look up the active sticky target inside *instances*.

        Return the candidate, its unavailable ID if absent, and the optional project binding.
        """
        with self._selection_lock:
            selection = self._selection
        if selection is None:
            return None, None, None
        pid, token, project = selection
        for inst in instances:
            if (inst.pid, inst.handshake.token) == (pid, token):
                return inst, None, project
        return None, f"pid:{pid}", project

    def load_handshake(self) -> HandshakeInfo:
        """Read and validate the active pinned handshake (or resolve when in registry mode)."""
        if self._pinned_handshake is not None:
            return self._pinned_handshake
        if self.is_pinned_single_file:
            return read_handshake(self.handshake_path)
        bound = self.for_target(None)
        assert bound._pinned_handshake is not None
        return bound._pinned_handshake

    def _make_pinned_client(
        self,
        handshake: HandshakeInfo,
        hs_path: Path,
        *,
        expected_project_path: str | None = None,
    ) -> OriginBridgeClient:
        return OriginBridgeClient(
            handshake_path=hs_path,
            pinned_handshake=handshake,
            expected_project_path=expected_project_path,
            connect_timeout_s=self._connect_timeout_s,
            default_timeout_s=self._default_timeout_s,
            heartbeat_timeout_s=self._heartbeat_timeout_s,
            discovery_timeout_s=self._discovery_timeout_s,
        )

    def pin_instance(self, instance: DiscoveredInstance) -> OriginBridgeClient:
        """Return a single-instance client pinned directly to a previously discovered instance."""
        return self._make_pinned_client(instance.handshake, instance.handshake_path)

    @staticmethod
    def _rpc_error(
        response: BridgeResponse, handshake: HandshakeInfo, method: str
    ) -> OriginMCPError:
        assert response.error is not None
        error = OriginMCPError.from_payload(response.error)
        if (
            error.code == ErrorCode.INVALID_REQUEST
            and method in REQUIRED_METHODS
            and (
                error.message == f"Unknown bridge RPC method: {method!r}."
                or error.message == f"Origin runtime does not support native {method!r}."
            )
        ):
            return update_required(
                f"Origin Bridge {handshake.resolved_instance_id} does not support "
                f"the required {method!r} RPC. Update is required.",
                component="bridge",
                method=method,
                pid=handshake.pid,
                bridge_version=handshake.bridge_version,
                bridge_error=error.message,
            )
        return error

    def _raw_rpc(
        self,
        handshake: HandshakeInfo,
        method: str,
        params: dict[str, Any],
        *,
        socket_timeout_s: float,
        handshake_path: Path | None = None,
        connect_timeout_s: float | None = None,
    ) -> BridgeResponse:
        request = BridgeRequest(
            protocol_version=PROTOCOL_VERSION,
            request_id=uuid.uuid4().hex,
            token=handshake.token,
            method=method,
            params=params,
        )
        eff_connect = (
            connect_timeout_s
            if connect_timeout_s is not None
            else min(self._connect_timeout_s, socket_timeout_s)
        )
        try:
            sock = socket.create_connection(
                (handshake.host, handshake.port),
                timeout=eff_connect,
            )
        except TimeoutError as exc:
            raise TimeoutError(
                f"Connecting to Origin bridge at {handshake.host}:{handshake.port} "
                f"timed out after {eff_connect:.2f}s."
            ) from exc
        except OSError as exc:
            raise OriginMCPError(
                ErrorCode.BRIDGE_UNREACHABLE,
                f"Cannot connect to Origin bridge at {handshake.host}:{handshake.port}: {exc}",
                details={
                    "host": handshake.host,
                    "port": handshake.port,
                    "handshake_path": str(handshake_path or self.handshake_path),
                    "connection_refused": _is_connection_refused(exc),
                },
                hint=(
                    "Open Origin using the registered User Files Folder. "
                    "Check the installation with origin-mcp doctor."
                ),
            ) from exc

        with sock:
            sock.settimeout(socket_timeout_s)
            try:
                send_frame(sock, request.model_dump(mode="json"))
                raw_resp = recv_frame(sock)
            except TimeoutError as exc:
                raise TimeoutError(
                    f"RPC '{method}' timed out after {socket_timeout_s:.2f}s."
                ) from exc
            except OSError as exc:
                raise OriginMCPError(
                    ErrorCode.BRIDGE_UNREACHABLE,
                    f"Connection to Origin bridge dropped during '{method}': {exc}",
                    details={"method": method, "host": handshake.host, "port": handshake.port},
                ) from exc

        if raw_resp.get("request_id") != request.request_id:
            raise OriginMCPError(
                ErrorCode.INTERNAL_ERROR,
                f"Bridge returned an unrelated response to '{method}'.",
                details={"method": method},
            )
        reported_protocol = raw_resp.get("protocol_version")
        if (
            type(reported_protocol) is int
            and reported_protocol > 0
            and reported_protocol != PROTOCOL_VERSION
        ):
            raise protocol_mismatch(handshake, reported_protocol)
        try:
            response = BridgeResponse.model_validate(raw_resp)
        except ValidationError as exc:
            raise OriginMCPError(
                ErrorCode.INTERNAL_ERROR,
                f"Bridge returned a malformed response envelope for '{method}': {exc}",
                details={"method": method},
            ) from exc
        if response.protocol_version != PROTOCOL_VERSION:
            raise protocol_mismatch(handshake, response.protocol_version)
        return response

    def _probe_single_candidate(
        self,
        *,
        hs_path: Path,
        info: HandshakeInfo,
        mtime_ns: int,
        size: int,
        is_legacy: bool,
        include_status: bool,
        prune_stale: bool,
        status_timeout_s: float,
        failure_box: list[DiscoveryFailure] | None = None,
    ) -> tuple[DiscoveredInstance | None, Path | None, Path | None]:
        """Probe one candidate and return ``(live_instance, pruned_path, unreachable_path)``."""

        def _record_failure(
            reason: str, detail: str = "", candidate: UnavailableBridge | None = None
        ) -> None:
            if failure_box is not None:
                if candidate is None:
                    candidate = UnavailableBridge(
                        info,
                        hs_path,
                        OriginMCPError(
                            ErrorCode.TIMEOUT
                            if reason == "timeout"
                            else ErrorCode.BRIDGE_UNREACHABLE,
                            f"Origin Bridge {info.resolved_instance_id}: {detail or reason}",
                            details={"pid": info.pid, "port": info.port, "reason": reason},
                            hint="Check the window or explicitly select a different target.",
                        ),
                    )
                failure_box.append(
                    DiscoveryFailure(
                        path=hs_path,
                        reason=reason,
                        detail=detail,
                        pid=info.pid,
                        port=info.port,
                        candidate=candidate,
                    )
                )

        hb_timeout = min(self._heartbeat_timeout_s, self._discovery_timeout_s)
        connect_timeout = min(1.25, hb_timeout)
        resp: BridgeResponse | None = None
        for attempt in range(2):
            try:
                resp = self._raw_rpc(
                    info,
                    "heartbeat",
                    {},
                    socket_timeout_s=hb_timeout,
                    handshake_path=hs_path,
                    connect_timeout_s=connect_timeout,
                )
                break
            except TimeoutError as exc:
                if attempt == 0:
                    time.sleep(0.05)
                    continue
                # Never prune on transient read/connect timeout (host may be briefly busy).
                _record_failure("timeout", str(exc))
                return None, None, hs_path
            except OriginMCPError as exc:
                if exc.code == ErrorCode.BRIDGE_UNREACHABLE and exc.details.get(
                    "connection_refused"
                ):
                    _record_failure("connection_refused", exc.message)
                    if prune_stale and _safe_unlink_if_unchanged(
                        hs_path, expected_mtime_ns=mtime_ns, expected_size=size
                    ):
                        return None, hs_path, None
                    return None, None, hs_path
                if "bridge_protocol_version" in exc.details:
                    _record_failure(
                        "protocol_mismatch", exc.message, IncompatibleBridge(info, hs_path, exc)
                    )
                    return None, None, hs_path
                _record_failure("connection_error", exc.message)
                return None, None, hs_path

        assert resp is not None
        if not resp.ok:
            if resp.error is not None and resp.error.code == ErrorCode.AUTH_FAILED:
                if prune_stale and _safe_unlink_if_unchanged(
                    hs_path, expected_mtime_ns=mtime_ns, expected_size=size
                ):
                    # Port recycled to a different process/instance -> stale handshake!
                    return None, hs_path, None
                _record_failure("auth_failed", resp.error.message)
                return None, None, hs_path
            err_detail = resp.error.message if resp.error is not None else "ok=False"
            _record_failure("malformed_response", err_detail)
            return None, None, hs_path

        try:
            hb = HeartbeatResult.model_validate(resp.result or {})
        except ValidationError as exc:
            _record_failure("malformed_response", str(exc))
            return None, None, hs_path

        if not hb.alive:
            _record_failure("malformed_response", "heartbeat reported alive=False")
            return None, None, hs_path

        if hb.pid != info.pid:
            # Ephemeral port recycled to a different Origin PID -> stale file!
            if prune_stale and _safe_unlink_if_unchanged(
                hs_path, expected_mtime_ns=mtime_ns, expected_size=size
            ):
                return None, hs_path, None
            _record_failure("pid_mismatch", f"expected pid {info.pid}, got {hb.pid}")
            return None, None, hs_path
        if info.protocol_version != PROTOCOL_VERSION:
            err = protocol_mismatch(info, info.protocol_version)
            _record_failure(
                "protocol_mismatch", err.message, IncompatibleBridge(info, hs_path, err)
            )
            return None, None, hs_path

        instance = DiscoveredInstance(
            handshake=info, handshake_path=hs_path, heartbeat=hb, is_legacy=is_legacy
        )
        if include_status:
            instance = self._read_status(instance, status_timeout_s)
        return instance, None, None

    def _read_status(self, inst: DiscoveredInstance, timeout_s: float) -> DiscoveredInstance:
        if inst.status is not None or inst.status_error is not None or inst.heartbeat.ui_blocked:
            return inst
        try:
            response = self._raw_rpc(
                inst.handshake,
                "status",
                {"timeout": timeout_s},
                socket_timeout_s=timeout_s + 0.5,
                handshake_path=inst.handshake_path,
                connect_timeout_s=min(1.25, self._connect_timeout_s),
            )
            if not response.ok:
                if response.error is None:
                    raise OriginMCPError(ErrorCode.INTERNAL_ERROR, "Status returned no error data.")
                raise self._rpc_error(response, inst.handshake, "status")
            return replace(inst, status=dict(response.result or {}))
        except TimeoutError as exc:
            error = OriginMCPError(
                ErrorCode.TIMEOUT, str(exc), details={"pid": inst.pid, "port": inst.port}
            )
            return replace(inst, status_error=error)
        except OriginMCPError as exc:
            return replace(inst, status_error=exc)

    def _refresh_statuses(
        self,
        instances: list[DiscoveredInstance],
        *,
        status_timeout_s: float = 4.0,
    ) -> list[DiscoveredInstance]:
        """Fetch live UI-thread ``status`` metadata for *instances* (without re-heartbeating)."""
        if all(
            inst.status is not None or inst.status_error or inst.heartbeat.ui_blocked
            for inst in instances
        ):
            return instances

        if len(instances) == 1:
            return [self._read_status(instances[0], status_timeout_s)]
        with ThreadPoolExecutor(max_workers=min(8, len(instances))) as pool:
            return list(pool.map(lambda inst: self._read_status(inst, status_timeout_s), instances))

    def discover_instances(
        self,
        *,
        include_status: bool = True,
        prune_stale: bool = True,
        status_timeout_s: float = 4.0,
    ) -> DiscoveryReport:
        """Discover all live Origin instances in parallel and prune verifiably stale files."""
        # Pinned resolved instance (created by for_target)
        if self._pinned_handshake is not None:
            hs_path = self.handshake_path
            failure_box: list[DiscoveryFailure] = []
            live, _, unreach = self._probe_single_candidate(
                hs_path=hs_path,
                info=self._pinned_handshake,
                mtime_ns=0,
                size=0,
                is_legacy=False,
                include_status=include_status,
                prune_stale=False,
                status_timeout_s=status_timeout_s,
                failure_box=failure_box,
            )
            return DiscoveryReport(
                instances=[live] if live is not None else [],
                unreachable_files=[unreach] if unreach is not None else [],
                unreachable_details=failure_box if unreach is not None else [],
            )

        # Explicitly pinned single-file mode (--handshake or ORIGIN_MCP_BRIDGE_HANDSHAKE)
        if self.is_pinned_single_file:
            hs_path = self.handshake_path
            if not hs_path.is_file():
                return DiscoveryReport()
            try:
                st = hs_path.stat()
                info = read_handshake(hs_path, check_protocol=False)
            except (OSError, OriginMCPError) as exc:
                return DiscoveryReport(
                    unreachable_files=[hs_path],
                    unreachable_details=[
                        DiscoveryFailure(path=hs_path, reason="malformed_response", detail=str(exc))
                    ],
                )
            failure_box = []
            live, _, unreach = self._probe_single_candidate(
                hs_path=hs_path,
                info=info,
                mtime_ns=st.st_mtime_ns,
                size=st.st_size,
                is_legacy=False,
                include_status=include_status,
                prune_stale=False,
                status_timeout_s=status_timeout_s,
                failure_box=failure_box,
            )
            return DiscoveryReport(
                instances=[live] if live is not None else [],
                unreachable_files=[unreach] if unreach is not None else [],
                unreachable_details=failure_box if unreach is not None else [],
            )

        # Multi-instance registry mode: scan instances/bridge-*.json + legacy bridge.json
        inst_dir = self.instances_dir
        legacy_path = self.legacy_handshake_path

        if prune_stale:
            _prune_stale_tmp_files(inst_dir)
            _prune_stale_tmp_files(legacy_path.parent)

        raw_candidates: list[tuple[Path, bool]] = []
        if inst_dir.is_dir():
            with contextlib.suppress(OSError):
                for p in sorted(inst_dir.glob("bridge-*.json")):
                    if p.is_file():
                        raw_candidates.append((p, False))
        if legacy_path.is_file():
            raw_candidates.append((legacy_path, True))

        pruned: list[Path] = []
        unreachable: list[Path] = []
        unreachable_details: list[DiscoveryFailure] = []
        valid_candidates: list[tuple[Path, HandshakeInfo, int, int, bool]] = []
        seen_keys: set[tuple[int, int, str]] = set()
        now = time.time()

        for cand_path, is_legacy in raw_candidates:
            try:
                st = cand_path.stat()
                raw_text = cand_path.read_text(encoding="utf-8")
                raw_data = json.loads(raw_text)
                info = HandshakeInfo.model_validate(raw_data)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
                reason = "unreadable" if isinstance(exc, OSError) else "malformed_response"
                # Only prune corrupt/truncated files older than 1.0s to avoid mid-write races.
                # Never unlink unreadable files (e.g. sharing lock / permission error).
                try:
                    st_chk = cand_path.stat()
                    age = now - st_chk.st_mtime
                except FileNotFoundError:
                    continue
                except OSError as stat_exc:
                    unreachable.append(cand_path)
                    unreachable_details.append(
                        DiscoveryFailure(
                            path=cand_path,
                            reason="unreadable",
                            detail=str(stat_exc),
                        )
                    )
                    continue
                if (
                    prune_stale
                    and reason == "malformed_response"
                    and age >= _CORRUPT_PRUNE_MIN_AGE_S
                ):
                    if _safe_unlink_if_unchanged(
                        cand_path,
                        expected_mtime_ns=st_chk.st_mtime_ns,
                        expected_size=st_chk.st_size,
                    ):
                        pruned.append(cand_path)
                else:
                    unreachable.append(cand_path)
                    unreachable_details.append(
                        DiscoveryFailure(
                            path=cand_path,
                            reason=reason,
                            detail=str(exc),
                        )
                    )
                continue

            dedup_key = (info.pid, info.port, info.token)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            valid_candidates.append((cand_path, info, st.st_mtime_ns, st.st_size, is_legacy))

        if not valid_candidates:
            return DiscoveryReport(
                pruned_files=pruned,
                unreachable_files=unreachable,
                unreachable_details=unreachable_details,
            )

        live_instances: list[DiscoveredInstance] = []
        pruned_details: list[DiscoveryFailure] = []
        max_workers = min(8, len(valid_candidates))
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs: list[tuple[Any, list[DiscoveryFailure]]] = []
            for cand_path, info, mtime_ns, size, is_legacy in valid_candidates:
                fbox: list[DiscoveryFailure] = []
                fut = pool.submit(
                    self._probe_single_candidate,
                    hs_path=cand_path,
                    info=info,
                    mtime_ns=mtime_ns,
                    size=size,
                    is_legacy=is_legacy,
                    include_status=include_status,
                    prune_stale=prune_stale,
                    status_timeout_s=status_timeout_s,
                    failure_box=fbox,
                )
                futs.append((fut, fbox))
            for fut, fbox in futs:
                live, pruned_path, unreach_path = fut.result()
                if live is not None:
                    live_instances.append(live)
                if pruned_path is not None:
                    pruned.append(pruned_path)
                    pruned_details.extend(fbox)
                if unreach_path is not None:
                    unreachable.append(unreach_path)
                    if fbox:
                        unreachable_details.extend(fbox)
                    else:
                        unreachable_details.append(
                            DiscoveryFailure(path=unreach_path, reason="unreachable")
                        )

        live_instances.sort(key=lambda inst: (inst.handshake.started_at, inst.pid))
        return DiscoveryReport(
            instances=live_instances,
            pruned_files=pruned,
            pruned_details=pruned_details,
            unreachable_files=unreachable,
            unreachable_details=unreachable_details,
        )

    def for_target(
        self,
        target: str | None = None,
        *,
        require_explicit_when_multiple: bool = False,
    ) -> OriginBridgeClient:
        """Resolve *target* once and return a client pinned to that exact Origin PID/token."""
        if self._pinned_handshake is not None and target is None:
            return self

        report = self.discover_instances(include_status=False, prune_stale=True)
        matched = self.resolve_target(
            report, target, require_explicit_when_multiple=require_explicit_when_multiple
        )
        matched.require_compatible()
        return self._make_pinned_client(
            matched.handshake,
            matched.handshake_path,
            expected_project_path=matched.expected_project_path,
        )

    def resolve_target(
        self,
        report: DiscoveryReport,
        target: str | None,
        *,
        require_explicit_when_multiple: bool = False,
    ) -> DiscoveredInstance:
        """Resolve one candidate using the same rules for diagnostics and MCP operations."""
        candidates = report.candidates

        def require_supported(candidate: BridgeCandidate) -> DiscoveredInstance:
            if isinstance(candidate, UnavailableBridge):
                raise candidate.error
            assert isinstance(candidate, DiscoveredInstance)
            return candidate

        if target is not None:
            selector = target.strip().lower()
            pruned = [f.candidate for f in report.pruned_details if f.candidate is not None]
            if selector.startswith(("pid:", "port:")) or (
                selector.isdigit()
                and any(
                    int(selector) in (candidate.pid, candidate.port)
                    for candidate in [*candidates, *pruned]
                )
            ):
                try:
                    return require_supported(match_target(candidates, target))
                except OriginMCPError as exc:
                    if exc.code != ErrorCode.ORIGIN_TARGET_NOT_FOUND or not pruned:
                        raise
                    # A refused, pruned handshake is diagnostic evidence only.
                    try:
                        stale = match_target(pruned, target)
                    except OriginMCPError:
                        raise exc from None
                    raise stale.error from None
            refreshed = self._refresh_statuses(report.instances)
            verified = [inst for inst in refreshed if inst.project_verified]
            candidates = [*refreshed, *report.failed_candidates]
            try:
                matched = match_target(verified, target)
            except OriginMCPError as exc:
                if exc.code != ErrorCode.ORIGIN_TARGET_NOT_FOUND:
                    raise
                # Unverified names can explain failure, but cannot select an instance.
                matched = require_supported(match_target(candidates, target))
                matched.require_status()

            unresolved: list[dict[str, Any]] = [
                inst.to_brief_dict() for inst in refreshed if not inst.project_verified
            ]
            for failure in report.unreachable_details:
                if failure.reason in ("connection_refused", "auth_failed", "pid_mismatch"):
                    continue
                if failure.candidate is not None:
                    unresolved.append(failure.candidate.to_brief_dict())
                else:
                    unresolved.append(failure.to_dict())
            if unresolved:
                raise OriginMCPError(
                    ErrorCode.AMBIGUOUS_ORIGIN_TARGET,
                    f"Cannot verify that project target {target!r} is unique.",
                    details={
                        "target": target,
                        "matched_instances": [matched.to_brief_dict()],
                        "instances": [inst.to_brief_dict() for inst in candidates],
                        "unresolved_instances": unresolved,
                    },
                    hint="Wait for project status or select the intended PID or port explicitly.",
                )
            matched.require_compatible()
            matched.require_status()
            return replace(matched, expected_project_path=matched.project_path)

        selected, absent_id, expected_project = self.resolve_selected(candidates)
        if absent_id is not None:
            raise OriginMCPError(
                ErrorCode.ORIGIN_TARGET_NOT_FOUND,
                (
                    f"Selected Origin instance {absent_id!r} is unavailable. "
                    "The session selection is still set."
                ),
                details={
                    "selected_target": absent_id,
                    "pruned_stale_details": [f.to_dict() for f in report.pruned_details],
                    "available_instances": [inst.to_brief_dict() for inst in candidates],
                },
                hint=(
                    "Pass a target explicitly, or use origin_status to select or clear the "
                    "session target."
                ),
            )

        if selected is not None and not require_explicit_when_multiple:
            return replace(require_supported(selected), expected_project_path=expected_project)

        if not report.instances and not report.incompatible:
            raise build_no_live_instances_error(self, report)

        if len(candidates) == 1:
            return require_supported(candidates[0])

        refreshed = self._refresh_statuses(report.instances)
        raise OriginMCPError(
            ErrorCode.AMBIGUOUS_ORIGIN_TARGET,
            (
                f"Multiple Origin Bridge candidates ({len(candidates)}) were found and no "
                "explicit target was specified."
            ),
            details={
                "instance_count": len(candidates),
                "selected_target": self.selected_target,
                "instances": [
                    inst.to_brief_dict(is_selected=self.is_selected(inst))
                    for inst in [*refreshed, *report.failed_candidates]
                ],
            },
            hint=(
                "Pass target='<project_name|full_path|pid:N|port:N>' on this tool call, or "
                "call origin_status(target='...', select=True) to set a session default."
            ),
        )

    def heartbeat(
        self,
        *,
        timeout: float | None = None,
        target: str | None = None,
    ) -> HeartbeatResult:
        """Probe the bridge's IO thread directly (never waits for Origin's UI thread)."""
        bound = self if (self._pinned_handshake is not None and target is None) else None
        if bound is None:
            if self.is_pinned_single_file and target is None:
                handshake = read_handshake(self.handshake_path)
                hs_path = self.handshake_path
            else:
                bound = self.for_target(target)
                assert bound._pinned_handshake is not None
                handshake = bound._pinned_handshake
                hs_path = bound.handshake_path
        else:
            assert bound._pinned_handshake is not None
            handshake = bound._pinned_handshake
            hs_path = bound.handshake_path

        hb_timeout = timeout if timeout is not None else self._heartbeat_timeout_s
        try:
            resp = self._raw_rpc(
                handshake,
                "heartbeat",
                {},
                socket_timeout_s=hb_timeout,
                handshake_path=hs_path,
            )
        except TimeoutError as exc:
            raise OriginMCPError(
                ErrorCode.BRIDGE_UNREACHABLE,
                f"Bridge IO heartbeat timed out after {hb_timeout:.2f}s.",
                details={"host": handshake.host, "port": handshake.port},
                hint="Origin may have exited or hung completely; check the Windows Origin window.",
            ) from exc

        if not resp.ok:
            if resp.error is not None:
                raise OriginMCPError.from_payload(resp.error)
            raise OriginMCPError(ErrorCode.INTERNAL_ERROR, "Bridge heartbeat returned ok=False.")

        try:
            return HeartbeatResult.model_validate(resp.result or {})
        except ValidationError as exc:
            raise OriginMCPError(
                ErrorCode.INTERNAL_ERROR,
                f"Bridge returned malformed heartbeat payload: {exc}",
            ) from exc

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Execute an authenticated bridge RPC with automatic UI-block vs busy-timeout diagnosis."""
        if self._pinned_handshake is not None and target is None:
            bound = self
            handshake = self._pinned_handshake
            hs_path = self.handshake_path
        else:
            bound = self.for_target(target)
            assert bound._pinned_handshake is not None
            handshake = bound._pinned_handshake
            hs_path = bound.handshake_path

        rpc_timeout = timeout if timeout is not None else self._default_timeout_s
        call_params = dict(params) if params is not None else {}
        if bound._expected_project_path is not None and method in (
            "run_labtalk",
            "eval_labtalk",
            "write_worksheet",
        ):
            call_params["expected_project_path"] = bound._expected_project_path
        if method not in ("heartbeat", "stop_bridge") and "timeout" not in call_params:
            call_params["timeout"] = rpc_timeout

        # Allow a tiny wire margin above the server-side UI wait so server-reported
        # ORIGIN_UI_BLOCKED / TIMEOUT responses arrive cleanly before the client socket times out.
        sock_timeout = (
            rpc_timeout + 0.75 if method not in ("heartbeat", "stop_bridge") else rpc_timeout
        )

        try:
            resp = bound._raw_rpc(
                handshake,
                method,
                call_params,
                socket_timeout_s=sock_timeout,
                handshake_path=hs_path,
            )
        except TimeoutError as exc:
            if method in ("heartbeat", "stop_bridge"):
                raise OriginMCPError(
                    ErrorCode.TIMEOUT,
                    f"Bridge RPC '{method}' timed out after {rpc_timeout:.2f}s.",
                    details={"method": method, "timeout_s": rpc_timeout},
                ) from exc
            # Probe IO-thread heartbeat to distinguish modal block, busy task, or dead bridge.
            try:
                hb = bound.heartbeat(timeout=self._heartbeat_timeout_s)
            except OriginMCPError as hb_error:
                if hb_error.details.get("update_required"):
                    raise
                raise OriginMCPError(
                    ErrorCode.BRIDGE_UNREACHABLE,
                    (
                        f"RPC '{method}' timed out after {rpc_timeout:.2f}s and IO heartbeat "
                        "also failed."
                    ),
                    details={"method": method, "timeout_s": rpc_timeout},
                    hint="Verify Origin 2027 is still running and restart the Origin MCP Bridge.",
                ) from exc

            if hb.ui_busy and not hb.ui_blocked:
                raise OriginMCPError(
                    ErrorCode.TIMEOUT,
                    (
                        f"Origin was busy executing '{method}' for more than {rpc_timeout:.2f}s "
                        f"(ui_busy_duration_s={hb.ui_busy_duration_s})."
                    ),
                    details={
                        "method": method,
                        "timeout_s": rpc_timeout,
                        "heartbeat": hb.model_dump(mode="json"),
                    },
                    hint=(
                        "Origin is actively processing a long operation (not blocked by a modal "
                        "dialog). Wait for completion or retry with a larger timeout_s."
                    ),
                ) from exc

            modal_info = (
                f" (active dialog: {hb.modal_dialog_title!r})" if hb.modal_dialog_title else ""
            )
            raise OriginMCPError(
                ErrorCode.ORIGIN_UI_BLOCKED,
                (
                    f"Origin's UI thread did not respond to '{method}' within {rpc_timeout:.2f}s, "
                    f"while the bridge IO thread is alive{modal_info}."
                ),
                details={
                    "method": method,
                    "timeout_s": rpc_timeout,
                    "heartbeat": hb.model_dump(mode="json"),
                },
                hint=(
                    "Origin is alive but its UI thread is blocked (typically by a modal dialog). "
                    "Dismiss the dialog in Origin, then retry. Save any project changes "
                    "and close Origin normally if needed; reopening starts the Bridge."
                ),
            ) from exc

        if not resp.ok:
            if resp.error is not None:
                raise self._rpc_error(resp, handshake, method)
            raise OriginMCPError(
                ErrorCode.INTERNAL_ERROR,
                f"Bridge RPC '{method}' failed without an error payload.",
            )

        return dict(resp.result or {})

    def status(
        self,
        *,
        timeout: float | None = None,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Query Origin UI-thread status (version, active project, window, visibility)."""
        return self.call("status", {}, timeout=timeout, target=target)

    def run_labtalk(
        self,
        script: str,
        *,
        capture_log: bool = True,
        read_only: bool = False,
        timeout: float | None = None,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Execute a LabTalk script on Origin's UI thread."""
        params: dict[str, Any] = {"script": script, "capture_log": capture_log}
        if read_only:
            params["read_only"] = True
        return self.call("run_labtalk", params, timeout=timeout, target=target)

    def eval_labtalk(
        self,
        expr: str,
        *,
        kind: str = "str",
        timeout: float | None = None,
        target: str | None = None,
    ) -> Any:
        """Evaluate a LabTalk string or float expression on Origin's UI thread."""
        res = self.call(
            "eval_labtalk",
            {"expr": expr, "kind": kind},
            timeout=timeout,
            target=target,
        )
        return res.get("value")

    def write_worksheet(
        self,
        *,
        book_name: str,
        columns: list[dict[str, Any]],
        sheet_index: int | None = None,
        sheet_name: str | None = None,
        start_row: int = 1,
        tail_policy: str = "clear_target_cols",
        timeout: float | None = None,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Write columns in-place to an existing worksheet via the native bridge RPC."""
        params: dict[str, Any] = {
            "book_name": book_name,
            "columns": columns,
            "sheet_index": sheet_index,
            "sheet_name": sheet_name,
            "start_row": start_row,
            "tail_policy": tail_policy,
        }
        return self.call("write_worksheet", params, timeout=timeout, target=target)

    def stop_bridge(
        self,
        *,
        timeout: float = 3.0,
        target: str | None = None,
    ) -> dict[str, Any]:
        """Gracefully stop the remote Origin bridge so Origin can close cleanly."""
        return self.call("stop_bridge", {}, timeout=timeout, target=target)
