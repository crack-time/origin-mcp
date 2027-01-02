"""Origin runtime abstraction and Origin 2027 embedded ``originpro`` adapter.

Pure Python standard library + Origin's bundled ``originpro``.
"""

from __future__ import annotations

import contextlib
import importlib
import ntpath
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

    def write_worksheet(
        self,
        *,
        book_name: str,
        columns: list[dict[str, Any]],
        sheet_index: int | None = None,
        sheet_name: str | None = None,
        start_row: int = 1,
        tail_policy: str = "clear_target_cols",
    ) -> dict[str, Any]: ...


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

    def get_project_path(self) -> str | None:
        op = self._get_op()
        try:
            proj_dir = str(op.get_lt_str("%X") or "")
            proj_name = str(op.get_lt_str("%G") or "")
            if proj_dir and proj_name:
                name = proj_name
                if not name.lower().endswith((".opju", ".opj")):
                    name += ".opju"
                return ntpath.normpath(ntpath.join(proj_dir, name))
            untitled_names = ("", "untitled", "untitled.opju", "untitled.opj")
            if proj_dir or proj_name.lower() not in untitled_names:
                return None
        except Exception:
            return None
        return ""

    def get_status(self) -> dict[str, Any]:
        op = self._get_op()
        version = self.get_origin_version()
        project_path = self.get_project_path()
        active_window = ""
        active_folder = ""
        visible = True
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
        """Write columns in-place into an existing worksheet via ``originpro``.

        Never creates a workbook or deletes/recreates the worksheet, preserving any graph curve
        bindings targeting ``[book]sheet!col``.
        """
        import math

        if isinstance(start_row, bool) or start_row < 1:
            raise ValueError("start_row must be an integer >= 1.")
        if sheet_index is not None and isinstance(sheet_index, bool):
            raise ValueError("sheet_index cannot be a boolean.")
        if tail_policy not in ("clear_target_cols", "preserve_tail"):
            raise ValueError(
                f"Invalid tail_policy {tail_policy!r}; expected 'clear_target_cols' "
                "or 'preserve_tail'."
            )
        if not columns:
            raise ValueError("columns must be non-empty.")

        op = self._get_op()
        wb = op.find_book("w", book_name)
        if wb is None:
            raise ValueError(f"Workbook '{book_name}' not found.")

        actual_book = str(getattr(wb, "name", "") or wb.obj.GetName())
        if actual_book.strip().lower() != book_name.strip().lower():
            raise ValueError(
                f"Resolved workbook '{actual_book}' does not match requested '{book_name}'."
            )

        nlayers = int(wb.obj.Layers.GetCount())
        if nlayers <= 0:
            raise ValueError(f"Workbook '{actual_book}' has no worksheets.")
        sheet_names = [str(wb.obj.Layers(i).GetName()) for i in range(nlayers)]

        if sheet_index is None and sheet_name is None:
            resolved_index = 1
        else:
            idx_from_index: int | None = None
            if sheet_index is not None:
                if sheet_index < 1 or sheet_index > nlayers:
                    raise ValueError(
                        f"sheet_index {sheet_index} out of range for workbook "
                        f"'{actual_book}' (1..{nlayers}; sheets={sheet_names})."
                    )
                idx_from_index = sheet_index

            idx_from_name: int | None = None
            if sheet_name is not None:
                matches = [i + 1 for i, nm in enumerate(sheet_names) if nm == sheet_name]
                if not matches:
                    raise ValueError(
                        f"Worksheet '{sheet_name}' not found in workbook '{actual_book}' "
                        f"(available: {sheet_names})."
                    )
                idx_from_name = matches[0]

            if (
                idx_from_index is not None
                and idx_from_name is not None
                and idx_from_index != idx_from_name
            ):
                raise ValueError(
                    f"sheet_index={idx_from_index} ('{sheet_names[idx_from_index - 1]}') "
                    f"disagrees with sheet_name='{sheet_name}' (index {idx_from_name})."
                )
            resolved_index = idx_from_index if idx_from_index is not None else int(idx_from_name)  # type: ignore[arg-type]

        wks = wb[resolved_index - 1]
        actual_sheet_name = sheet_names[resolved_index - 1]
        rows_before = int(wks.rows)

        # Validate consistent lengths and unique column indices.
        seen_cols: set[int] = set()
        expected_len: int | None = None
        max_col_index = 0
        for col_spec in columns:
            raw_idx = col_spec["index"]
            if isinstance(raw_idx, bool):
                raise ValueError("Column index cannot be a boolean.")
            c_idx = int(raw_idx)
            if c_idx < 1:
                raise ValueError(f"Column index must be >= 1, got {c_idx}.")
            if c_idx in seen_cols:
                raise ValueError(f"Duplicate target column index {c_idx}.")
            seen_cols.add(c_idx)
            max_col_index = max(max_col_index, c_idx)
            vals = col_spec["values"]
            if not isinstance(vals, list) or len(vals) == 0:
                raise ValueError(f"Column {c_idx} values must be a non-empty list.")
            for row_offset, v in enumerate(vals):
                if isinstance(v, bool):
                    raise ValueError(
                        f"Boolean value at column {c_idx} row {start_row + row_offset} "
                        "is not supported."
                    )
            if expected_len is None:
                expected_len = len(vals)
            elif len(vals) != expected_len:
                raise ValueError(
                    f"All written columns must have the same length; expected {expected_len}, "
                    f"got {len(vals)} for column {c_idx}."
                )

        assert expected_len is not None
        rows_written = expected_len
        start0 = start_row - 1
        end_row_1based = start_row + rows_written - 1

        if int(wks.cols) < max_col_index:
            wks.cols = max_col_index

        po_obj = getattr(op, "po", None)
        df_text_code = getattr(po_obj, "DF_TEXT", None)
        desig_to_axis = {
            "Y": "Y",
            "Disregard": "N",
            "YErr": "E",
            "X": "X",
            "Label": "L",
            "Z": "Z",
            "XErr": "M",
        }
        code_to_desig = {
            1: "Y",
            2: "Disregard",
            3: "YErr",
            4: "X",
            5: "Label",
            6: "Z",
            7: "XErr",
        }

        for col_spec in columns:
            c_idx = int(col_spec["index"])
            col0 = c_idx - 1
            raw_vals: list[Any] = col_spec["values"]
            has_str = any(isinstance(v, str) for v in raw_vals if v is not None)
            has_num = any(
                isinstance(v, (int, float)) and not isinstance(v, bool)
                for v in raw_vals
                if v is not None
            )
            is_text = has_str and not has_num
            colobj = wks.obj[col0]
            col_fmt: Any = None
            with contextlib.suppress(Exception):
                col_fmt = colobj.GetDataFormat()
            col_is_text = is_text or (
                not has_num and df_text_code is not None and col_fmt == df_text_code
            )
            py_vals = [("" if col_is_text else math.nan) if v is None else v for v in raw_vals]
            # Origin 2027 CPyColumn.SetData(data, start) behavior depends on column DataFormat:
            # - DF_TEXT (1) / DF_TEXT_NUMERIC (9) truncate to `start + len(data)`.
            # - DF_DOUBLE (0) leaves trailing rows intact beyond `start + len(data)`.
            # Therefore:
            # - For `preserve_tail`, merge existing rows after `start + len(data)` first.
            # - For `clear_target_cols`, clamp via `SetUpperBound(end_row_1based - 1)` so EVERY
            #   column format shrinks deterministically without literal "--" tail strings.
            if tail_policy == "preserve_tail" and rows_before > end_row_1based:
                tail_start0 = start0 + rows_written
                existing_tail: list[Any] = []
                with contextlib.suppress(Exception):
                    existing_tail = list(wks._cgetdata(colobj, tail_start0, -1) or [])
                if existing_tail:
                    py_vals = py_vals + existing_tail
            colobj.SetData(py_vals, start0)
            if tail_policy == "clear_target_cols":
                target_ub = end_row_1based - 1
                if int(colobj.GetUpperBound()) > target_ub:
                    colobj.SetUpperBound(target_ub)

            if col_spec.get("long_name") is not None:
                colobj.SetLongName(str(col_spec["long_name"]))
            if col_spec.get("units") is not None:
                colobj.SetUnits(str(col_spec["units"]))
            if col_spec.get("comments") is not None:
                colobj.SetComments(str(col_spec["comments"]))
            desig = col_spec.get("designation")
            if desig is not None:
                axis = desig_to_axis.get(str(desig))
                if axis is None:
                    raise ValueError(f"Unsupported column designation {desig!r}.")
                wks.obj.SetColDesignations(axis, 0, col0, col0)

        def _read_cell(row1: int, col0: int) -> float | str | None:
            row0 = row1 - 1
            raw_cell: Any = None
            with contextlib.suppress(Exception):
                data = wks._cgetdata(wks.obj[col0], row0, row0)
                if data:
                    raw_cell = data[0]
            if raw_cell is None:
                with contextlib.suppress(Exception):
                    text = str(wks.cell(row0, col0))
                    if text == "" or text == "--":
                        return None
                    try:
                        val = float(text)
                        return val if math.isfinite(val) else None
                    except ValueError:
                        return text
                return None
            if isinstance(raw_cell, bool):
                return str(raw_cell)
            if isinstance(raw_cell, (int, float)):
                fval = float(raw_cell)
                return fval if math.isfinite(fval) else None
            text = str(raw_cell)
            if text == "" or text == "--":
                return None
            return text

        mid_row = start_row + (rows_written - 1) // 2
        endpoint_samples: list[dict[str, Any]] = []
        for col_spec in columns:
            c_idx = int(col_spec["index"])
            col0 = c_idx - 1
            endpoint_samples.append(
                {
                    "index": c_idx,
                    "first": _read_cell(start_row, col0),
                    "mid": _read_cell(mid_row, col0),
                    "last": _read_cell(end_row_1based, col0),
                }
            )

        rows_after = int(wks.rows)
        cols_after = int(wks.cols)
        col_summaries: list[dict[str, Any]] = []
        for c_idx in range(1, cols_after + 1):
            colobj = wks.obj[c_idx - 1]
            desig_val: str | None = None
            with contextlib.suppress(Exception):
                code = int(wks.get_int(f"col{c_idx}.type"))
                desig_val = code_to_desig.get(code)
            col_summaries.append(
                {
                    "index": c_idx,
                    "long_name": str(colobj.GetLongName() or ""),
                    "units": str(colobj.GetUnits() or ""),
                    "comments": str(colobj.GetComments() or ""),
                    "designation": desig_val,
                }
            )

        return {
            "book_name": actual_book,
            "sheet_index": resolved_index,
            "sheet_name": actual_sheet_name,
            "rows": rows_after,
            "cols": cols_after,
            "rows_written": rows_written,
            "endpoint_samples": endpoint_samples,
            "columns": col_summaries,
            "active_window": actual_book,
        }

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
            caught_exc: Exception | None = None
            ok = False
            try:
                ok = bool(op.lt_exec(script))
            except Exception as exc:
                caught_exc = exc
            elapsed_ms = (time.monotonic() - start) * 1000.0
            active_window = ""
            with contextlib.suppress(Exception):
                active_window = str(op.get_lt_str("%H") or "")
            if caught_exc is not None:
                with contextlib.suppress(Exception):
                    caught_exc.log = ""  # type: ignore[attr-defined]
                    caught_exc.active_window = active_window  # type: ignore[attr-defined]
                    caught_exc.elapsed_ms = round(elapsed_ms, 2)  # type: ignore[attr-defined]
                raise caught_exc
            return {
                "ok": ok,
                "log": "",
                "elapsed_ms": round(elapsed_ms, 2),
                "active_window": active_window,
            }

        old_redir: int | None = None
        prev_z: str | None = None
        captured = ""
        ok = False
        caught_exc = None

        try:
            with contextlib.suppress(Exception):
                old_redir = int(op.lt_int("type.redirection"))
            if old_redir is not None:
                with contextlib.suppress(Exception):
                    prev_z = str(op.get_lt_str("%Z") or "")
                op.lt_exec(f'%Z = ""; type.redirection = {_RDIR_REGISTER_Z};')
            try:
                ok = bool(op.lt_exec(script))
            except Exception as exc:
                caught_exc = exc
            finally:
                if old_redir is not None:
                    with contextlib.suppress(Exception):
                        captured = str(op.get_lt_str("%Z") or "")
        finally:
            if old_redir is not None:
                with contextlib.suppress(Exception):
                    op.lt_exec(f"type.redirection = {old_redir};")
                if prev_z is not None:
                    with contextlib.suppress(Exception):
                        op.set_lt_str("%Z", prev_z)

        elapsed_ms = (time.monotonic() - start) * 1000.0
        active_window = ""
        with contextlib.suppress(Exception):
            active_window = str(op.get_lt_str("%H") or "")
        if caught_exc is not None:
            with contextlib.suppress(Exception):
                caught_exc.log = captured  # type: ignore[attr-defined]
                caught_exc.active_window = active_window  # type: ignore[attr-defined]
                caught_exc.elapsed_ms = round(elapsed_ms, 2)  # type: ignore[attr-defined]
            raise caught_exc
        return {
            "ok": ok,
            "log": captured,
            "elapsed_ms": round(elapsed_ms, 2),
            "active_window": active_window,
        }
