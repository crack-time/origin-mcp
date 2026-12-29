"""Origin runtime abstraction and Origin 2027 embedded ``originpro`` adapter.

Pure Python standard library + Origin's bundled ``originpro``.
"""

from __future__ import annotations

import contextlib
import importlib
import time
import uuid
from typing import Any, Protocol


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

    Captures ``type`` log output reliably via a temporary hidden Notes window
    (``type.redirection = 2``), hides it via ``notes_obj.show = False``, fails
    explicitly if ``new_notes`` returns ``None``, restores ``type.redirection``
    and ``type.notes$`` unconditionally in ``finally``, and preserves a clean
    ``doc.modified == 0`` flag on ``read_only=True`` calls.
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

        prev_window = ""
        old_redir = 1
        old_notes = ""
        was_clean = False
        notes_obj: Any = None
        notes_name = f"OMCPlog{uuid.uuid4().hex[:8]}"

        try:
            with contextlib.suppress(Exception):
                prev_window = str(op.get_lt_str("%H") or "")
            with contextlib.suppress(Exception):
                old_redir = int(op.lt_int("type.redirection"))
            with contextlib.suppress(Exception):
                old_notes = str(op.get_lt_str("type.notes$") or "")
            if read_only:
                try:
                    op.lt_exec("int __omcp_mod = 1; doc -mg __omcp_mod;")
                    was_clean = int(op.lt_int("__omcp_mod")) == 0
                except Exception:
                    was_clean = False
                finally:
                    with contextlib.suppress(Exception):
                        op.lt_exec("del -v __omcp_mod;")

            notes_obj = op.new_notes(notes_name)
            if notes_obj is None:
                raise RuntimeError(
                    f"Origin op.new_notes({notes_name!r}) returned None; cannot capture log."
                )

            actual_notes_name = str(getattr(notes_obj, "name", notes_name) or notes_name)
            # Hide using originpro's native `Notes.show = False` (NOT invalid `win -h 1 <name>`).
            try:
                notes_obj.show = False
            except Exception:
                with contextlib.suppress(Exception):
                    op.lt_exec("win -h 1;")

            if prev_window:
                safe_prev = prev_window.replace('"', '""')
                op.lt_exec(
                    f'string __omcp_prev$ = "{safe_prev}"; '
                    "win -a %(__omcp_prev$); "
                    "del -vs __omcp_prev$;"
                )

            op.lt_exec(f'type.notes$ = "{actual_notes_name}"; type.redirection = 2;')
            ok = bool(op.lt_exec(script))
            captured = str(getattr(notes_obj, "text", "") or "")
        finally:
            with contextlib.suppress(Exception):
                safe_old_notes = old_notes.replace('"', '""')
                op.lt_exec(f'type.redirection = {old_redir}; type.notes$ = "{safe_old_notes}";')
            if notes_obj is not None:
                try:
                    notes_obj.destroy()
                except Exception:
                    with contextlib.suppress(Exception):
                        op.lt_exec(f"win -cn {getattr(notes_obj, 'name', notes_name)};")
            if read_only and was_clean:
                # Clear dirty flag caused solely by creating/destroying the temporary Notes window.
                with contextlib.suppress(Exception):
                    op.lt_exec("doc -s;")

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
