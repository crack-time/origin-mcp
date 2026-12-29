"""Origin runtime abstraction and Origin 2027 embedded ``originpro`` adapter.

Pure Python standard library + Origin's bundled ``originpro``.
"""

from __future__ import annotations

import contextlib
import importlib
import time
from typing import Any, Protocol

# Origin 2027 native LabTalk redirection flag for in-memory `%Z` string register
# (verified against Origin 2027 `sys_utils.c` `RDIR_REGISTER_Z = 0x00000800` and live Origin 10.40).
_RDIR_REGISTER_Z = 2048


class OriginRuntime(Protocol):
    """Minimal interface executed strictly on Origin's main UI thread."""

    def get_origin_version(self) -> str: ...

    def get_status(self) -> dict[str, Any]: ...

    def run_labtalk(
        self,
        script: str,
        *,
        capture_log: bool = True,
        read_only: bool = False,
    ) -> dict[str, Any]: ...

    def eval_str(self, expr: str) -> str: ...

    def eval_float(self, expr: str) -> float: ...


class EmbeddedOriginRuntime:
    """Adapter around Origin 2027's embedded ``originpro`` package.

    Captures ``type`` log output in memory via Origin's native ``type.redirection = 2048``
    (``RDIR_REGISTER_Z`` -> ``%Z``):
    - Zero temporary Notes windows created (zero UI flicker).
    - Zero project dirty-flag mutation (safe for both clean and unsaved ``.opju`` projects).
    - Restores ``type.redirection`` and previous ``%Z`` unconditionally in ``finally``.
    """

    def __init__(self, op_module: Any | None = None) -> None:
        self._op: Any | None = op_module

    def _get_op(self) -> Any:
        if self._op is None:
            self._op = importlib.import_module("originpro")
        return self._op

    def get_origin_version(self) -> str:
        op = self._get_op()
        try:
            ver = op.lt_float("@V")
            return f"{ver:.2f}"
        except Exception:
            return "unknown"

    def get_status(self) -> dict[str, Any]:
        op = self._get_op()
        version = self.get_origin_version()
        project_path = ""
        active_window = ""
        active_folder = ""
        visible = True
        try:
            proj_dir = str(op.get_lt_str("%X") or "")
            proj_name = str(op.get_lt_str("%G") or "")
            if proj_dir and proj_name:
                project_path = (
                    f"{proj_dir}{proj_name}.opju"
                    if not proj_name.lower().endswith((".opju", ".opj"))
                    else f"{proj_dir}{proj_name}"
                )
            elif proj_dir:
                project_path = proj_dir
        except Exception:
            project_path = ""
        try:
            active_window = str(op.get_lt_str("%H") or "")
        except Exception:
            active_window = ""

        # Prefer originpro.pe.search() if available; else fall back to pe_path and clean up var.
        pe_obj = getattr(op, "pe", None)
        if pe_obj is not None and callable(getattr(pe_obj, "search", None)):
            with contextlib.suppress(Exception):
                active_folder = str(pe_obj.search() or "")
        if not active_folder:
            try:
                op.lt_exec('string __omcp_pwd$ = ""; pe_path path:=__omcp_pwd$;')
                active_folder = str(op.get_lt_str("__omcp_pwd") or "")
            except Exception:
                active_folder = ""
            finally:
                with contextlib.suppress(Exception):
                    op.lt_exec("del -vs __omcp_pwd$;")

        try:
            visible = bool(op.get_show())
        except Exception:
            visible = True
        return {
            "origin_version": version,
            "project_path": project_path,
            "active_window": active_window,
            "active_folder": active_folder,
            "visible": visible,
        }

    def eval_str(self, expr: str) -> str:
        op = self._get_op()
        return str(op.get_lt_str(expr) or "")

    def eval_float(self, expr: str) -> float:
        op = self._get_op()
        return float(op.lt_float(expr))

    def run_labtalk(
        self,
        script: str,
        *,
        capture_log: bool = True,
        read_only: bool = False,
    ) -> dict[str, Any]:
        del read_only  # `%Z` capture never mutates project dirty state!
        op = self._get_op()
        start = time.monotonic()

        if not capture_log:
            ok = bool(op.lt_exec(script))
            elapsed_ms = (time.monotonic() - start) * 1000.0
            active_window = ""
            with contextlib.suppress(Exception):
                active_window = str(op.get_lt_str("%H") or "")
            return {
                "ok": ok,
                "log": "",
                "elapsed_ms": round(elapsed_ms, 2),
                "active_window": active_window,
            }

        old_redir = _RDIR_REGISTER_Z
        prev_z = ""
        captured = ""
        ok = False

        try:
            with contextlib.suppress(Exception):
                old_redir = int(op.lt_int("type.redirection"))
            with contextlib.suppress(Exception):
                prev_z = str(op.get_lt_str("%Z") or "")

            op.lt_exec(f'%Z = ""; type.redirection = {_RDIR_REGISTER_Z};')
            ok = bool(op.lt_exec(script))
            with contextlib.suppress(Exception):
                captured = str(op.get_lt_str("%Z") or "")
        finally:
            with contextlib.suppress(Exception):
                op.lt_exec(f"type.redirection = {old_redir};")
            with contextlib.suppress(Exception):
                op.set_lt_str("%Z", prev_z)

        elapsed_ms = (time.monotonic() - start) * 1000.0
        active_window = ""
        with contextlib.suppress(Exception):
            active_window = str(op.get_lt_str("%H") or "")
        return {
            "ok": ok,
            "log": captured,
            "elapsed_ms": round(elapsed_ms, 2),
            "active_window": active_window,
        }
