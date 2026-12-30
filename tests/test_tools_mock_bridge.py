"""End-to-end offline tests of all 12 MCP tools over a strict TCP loopback Mock Origin Bridge."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent

from _png import _make_minimal_png
from origin_mcp import paths as paths_mod
from origin_mcp.bridge.dispatcher import ThreadPumpDispatcher
from origin_mcp.bridge.server import OriginBridgeServer
from origin_mcp.bridge_client import OriginBridgeClient
from origin_mcp.labtalk import FIELD_SEP, SENTINEL, mm_to_page_units
from origin_mcp.protocol import ErrorCode, OriginMCPError
from origin_mcp.server import TOOL_NAMES, create_server
from origin_mcp.tools import implementations as impl
from origin_mcp.tools.models import (
    ColumnMetadataSpec,
    CurveStyleSpec,
    DerivedColumnSpec,
    LabelSpec,
    LayerComposeSpec,
    LayerStyleSpec,
    PlotBindingSpec,
    RowRangeSpec,
    WriteColumnSpec,
)

_FS = FIELD_SEP


class StrictMockOriginRuntime:
    """Strict mock validating Origin 2027 LabTalk rules and simulating all 12 tools."""

    # Forbidden invalid Origin 2027 patterns (M8: mock MUST reject broken LabTalk!).
    _FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
        ("doc -e LB iterates worksheets, not labels", re.compile(r"\bdoc\s+-e\s+LB\b")),
        ("invalid $(%(%B).x) double indirection", re.compile(r"\$\(%\(%B\)\.")),
        ("literal-quoted win -a", re.compile(r'\bwin\s+-a\s+"')),
        ("non-existent layer.x2.show/y2.show", re.compile(r"\blayer\.(?:x|y|x2|y2)\.show\s*=")),
        ("invalid %(xof(%C)) substitution", re.compile(r"%\(xof\(%C\)\)")),
        ("nested %(col($(__ci))[L]$)", re.compile(r"%\(col\(\$\(__ci\)\)")),
        ("count(%C, 1) ignores missing values", re.compile(r"\bcount\(%C,\s*1\)")),
        ("pfit2l margin:=page is invalid", re.compile(r"\bpfit2l\b[^\n;]*\bmargin:=page\b")),
        ("1-arg exist(name) without , 16", re.compile(r"\bexist\(\s*[A-Za-z_]\w*\s*\)")),
        (
            "empty label -s -n <name>; fails in Origin",
            re.compile(r"\blabel\s+-s\s+-n\s+[A-Za-z_]\w*\s*;"),
        ),
        ("fragile char(31)$ non-printable separator", re.compile(r"char\s*\(\s*31\s*\)")),
        ("invalid layer.count property in Origin 2027", re.compile(r"\blayer\.count\b")),
        (
            "layer.x2.showLabels = 0 aliases bottom X labels in Origin 2027",
            re.compile(r"\blayer\.x2\.showLabels\s*=\s*0"),
        ),
    )

    def __init__(self) -> None:
        self.executed_scripts: list[str] = []
        self.saved_project_calls: int = 0
        self.active_folder = "/"
        self.active_window = "Graph1"
        self.book_counter = 0
        self.graph_counter = 1

        # Fault-injection knobs for targeted regression tests:
        self.inject_stale_dataset: str | None = None
        self.inject_label_drift_x: float = 0.0
        self.force_ok_false: bool = False

        # Pre-populated project objects (including `|` in Long Names to test H10!)
        self.workbooks: dict[str, dict[str, Any]] = {
            "FeDOS1": {
                "long_name": "Fe DOS | 0V vs 1V",
                "folder": "/DOS",
                "rows": 5,
                "cols": [
                    {
                        "long_name": "|E - E_F|",
                        "units": "eV",
                        "comments": "",
                        "type": 4,
                        "values": [-5.0, -2.5, 0.0, 2.5, 5.0],
                    },
                    {
                        "long_name": "DOS | 0V",
                        "units": "states/eV",
                        "comments": "",
                        "type": 1,
                        "values": [0.1, 0.8, 3.2, 1.1, 0.2],
                    },
                    {
                        "long_name": "DOS | 1V",
                        "units": "states/eV",
                        "comments": "",
                        "type": 1,
                        "values": [0.2, 0.9, 3.5, 1.2, 0.3],
                    },
                    {
                        "long_name": "AltX",
                        "units": "eV",
                        "comments": "",
                        "type": 4,
                        "values": [-10.0, -5.0, 0.0, 5.0, 10.0],
                    },
                ],
            }
        }
        self.graphs: dict[str, dict[str, Any]] = {
            "Graph1": {
                "long_name": "SeedGraph | Summary",
                "folder": "/DOS",
                "width_mm": 180.0,
                "height_mm": 50.0,
                "layers": {
                    1: {
                        "left": 12.0,
                        "top": 5.6,
                        "width": 33.0,
                        "height": 33.0,
                        "fixed": 1,
                        "x_from": -5.0,
                        "x_to": 5.0,
                        "y_from": -0.5,
                        "y_to": 4.5,
                        "x_inc": 2.0,
                        "y_inc": 1.0,
                        "x_minor": 1,
                        "y_minor": 1,
                        "x_ticks": 10,
                        "y_ticks": 10,
                        "x_tl": 3.4,
                        "x_mtl": 2.0,
                        "y_tl": 3.4,
                        "y_mtl": 2.0,
                        "x_show": 1,
                        "y_show": 1,
                        "x_pt": 7.5,
                        "y_pt": 7.5,
                        "plots": [("FeDOS1_A", "FeDOS1_B")],
                        "labels": {
                            "legend": {
                                "type": 3,
                                "attach": 2,
                                "fsize": 7.5,
                                "rotate": 0.0,
                                "x": 2.8,
                                "y": 4.0,
                            }
                        },
                    },
                    2: {
                        "left": 60.0,
                        "top": 5.6,
                        "width": 33.0,
                        "height": 33.0,
                        "fixed": 1,
                        "x_from": -5.0,
                        "x_to": 5.0,
                        "y_from": -0.1,
                        "y_to": 0.7,
                        "x_inc": 2.0,
                        "y_inc": 0.2,
                        "x_minor": 1,
                        "y_minor": 1,
                        "x_ticks": 10,
                        "y_ticks": 10,
                        "x_tl": 3.4,
                        "x_mtl": 2.0,
                        "y_tl": 3.4,
                        "y_mtl": 2.0,
                        "x_show": 1,
                        "y_show": 1,
                        "x_pt": 7.5,
                        "y_pt": 7.5,
                        "plots": [("FeDOS1_A", "FeDOS1_C")],
                        "labels": {},
                    },
                },
            }
        }

    def get_origin_version(self) -> str:
        return "10.40"

    def get_status(self) -> dict[str, Any]:
        return {
            "origin_version": "10.40",
            "project_path": r"C:\Users\alice\work\sample.opju",
            "active_window": self.active_window,
            "active_folder": self.active_folder,
            "visible": True,
        }

    def eval_str(self, expr: str) -> str:
        return self.active_window if expr == "%H" else ""

    def eval_float(self, expr: str) -> float:
        return 10.40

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
        import math

        if book_name not in self.workbooks:
            raise ValueError(f"Workbook '{book_name}' not found.")
        book = self.workbooks[book_name]
        sheet_names = list(book.get("sheet_names") or [book.get("sheet_name") or "Sheet1"])
        if sheet_index is None and sheet_name is None:
            resolved_idx = 1
        else:
            idx_i: int | None = None
            if sheet_index is not None:
                if not 1 <= sheet_index <= len(sheet_names):
                    raise ValueError(
                        f"sheet_index {sheet_index} out of range (1..{len(sheet_names)})."
                    )
                idx_i = sheet_index
            idx_n: int | None = None
            if sheet_name is not None:
                if sheet_name not in sheet_names:
                    raise ValueError(f"Worksheet '{sheet_name}' not found.")
                idx_n = sheet_names.index(sheet_name) + 1
            if idx_i is not None and idx_n is not None and idx_i != idx_n:
                raise ValueError(f"sheet_index={idx_i} disagrees with sheet_name='{sheet_name}'.")
            resolved_idx = idx_i if idx_i is not None else int(idx_n or 1)

        # Preserve sheet/book objects in-place (simulating live curve bindings).
        rows_before = int(book["rows"])
        rows_written = len(columns[0]["values"])
        start0 = start_row - 1
        end_row = start_row + rows_written - 1
        code_map = {"Y": 1, "Disregard": 2, "YErr": 3, "X": 4, "Label": 5, "Z": 6, "XErr": 7}
        rev_map = {v: k for k, v in code_map.items()}

        max_col = max(int(c["index"]) for c in columns)
        while len(book["cols"]) < max_col:
            book["cols"].append(
                {"long_name": "", "units": "", "comments": "", "type": 1, "values": []}
            )

        for spec in columns:
            c0 = int(spec["index"]) - 1
            col_obj = book["cols"][c0]
            vals: list[Any] = list(col_obj["values"])
            target_len = max(len(vals), end_row)
            if len(vals) < target_len:
                vals.extend([None] * (target_len - len(vals)))
            for offset, v in enumerate(spec["values"]):
                vals[start0 + offset] = v
            if tail_policy == "clear_target_cols" and rows_before > end_row:
                for r in range(end_row, len(vals)):
                    vals[r] = None
            col_obj["values"] = vals
            if spec.get("long_name") is not None:
                col_obj["long_name"] = str(spec["long_name"])
            if spec.get("units") is not None:
                col_obj["units"] = str(spec["units"])
            if spec.get("comments") is not None:
                col_obj["comments"] = str(spec["comments"])
            if spec.get("designation") is not None:
                col_obj["type"] = code_map[str(spec["designation"])]

        def _col_maxrow(values: list[Any]) -> int:
            for i in range(len(values) - 1, -1, -1):
                v = values[i]
                if v is not None and v != "" and not (isinstance(v, float) and math.isnan(v)):
                    return i + 1
            return 0

        book["rows"] = max((_col_maxrow(c["values"]) for c in book["cols"]), default=0)
        mid_row = start_row + (rows_written - 1) // 2
        samples = []
        for spec in columns:
            c_idx = int(spec["index"])
            vals = book["cols"][c_idx - 1]["values"]
            samples.append(
                {
                    "index": c_idx,
                    "first": vals[start_row - 1],
                    "mid": vals[mid_row - 1],
                    "last": vals[end_row - 1],
                }
            )
        return {
            "book_name": book_name,
            "sheet_index": resolved_idx,
            "sheet_name": sheet_names[resolved_idx - 1],
            "rows": book["rows"],
            "cols": len(book["cols"]),
            "rows_written": rows_written,
            "endpoint_samples": samples,
            "columns": [
                {
                    "index": i,
                    "long_name": c["long_name"],
                    "units": c["units"],
                    "comments": c["comments"],
                    "designation": rev_map.get(c["type"]),
                }
                for i, c in enumerate(book["cols"], start=1)
            ],
            "active_window": book_name,
        }

    def _validate_strict_labtalk(self, script: str) -> None:
        for reason, pat in self._FORBIDDEN_PATTERNS:
            if pat.search(script):
                raise AssertionError(f"StrictMockOriginRuntime rejected script: {reason}\n{script}")
        for m in re.finditer(r"\bwdelrows\b([^\n;]*)", script):
            args = m.group(1)
            if "skip:=0" not in args or "[" in args:
                raise AssertionError(f"StrictMockOriginRuntime rejected wdelrows: {m.group(0)}")

    def run_labtalk(
        self, script: str, *, capture_log: bool = True, read_only: bool = False
    ) -> dict[str, Any]:
        self.executed_scripts.append(script)
        self._validate_strict_labtalk(script)

        if self.force_ok_false:
            return {
                "ok": False,
                "log": "Simulated Origin lt_exec failure",
                "elapsed_ms": 1.0,
                "active_window": self.active_window,
            }

        if re.search(r"(?:^|[;\s])save\b", script, re.IGNORECASE):
            self.saved_project_calls += 1

        logs: list[str] = []

        pe_match = re.search(r'pe_cd\s+"([^"]+)"', script)
        if pe_match:
            self.active_folder = pe_match.group(1)
        elif "pe_cd /;" in script:
            segs = re.findall(r'pe_mkdir\s+folder:="([^"]+)"', script)
            self.active_folder = "/" + "/".join(segs) if segs else "/"

        # Safe window activation via string variable substitution (`win -a %(__omcp_win$);`)
        win_var = re.search(
            r'string\s+__omcp_win\$\s*=\s*"([^"]+)";\s*\n\s*win\s+-a\s+%\(__omcp_win\$\);', script
        )
        if win_var:
            target = win_var.group(1)
            if target in self.graphs or target in self.workbooks:
                self.active_window = target
            # If target does not exist in Origin, active_window stays unchanged.

        # 1. Bounded project listing (simulate Origin's finite log capture).
        if f"{SENTINEL}{_FS}LIST_END" in script:
            kind = "GRAPH" if f"{SENTINEL}{_FS}GRAPH" in script else "BOOK"
            offset_m = re.search(r"int __omcp_offset = (\d+)", script)
            limit_m = re.search(r"int __omcp_limit = (\d+)", script)
            offset = int(offset_m.group(1)) if offset_m else 0
            limit = int(limit_m.group(1)) if limit_m else 12
            collection = self.graphs if kind == "GRAPH" else self.workbooks
            for name, item in list(collection.items())[offset : offset + limit]:
                if kind == "GRAPH":
                    info = [
                        f"{mm_to_page_units(item['width_mm'], 3):.2f}",
                        f"{mm_to_page_units(item['height_mm'], 3):.2f}",
                        "3",
                        str(len(item["layers"])),
                    ]
                else:
                    info = [str(item["rows"]), str(len(item["cols"]))]
                logs.append(
                    _FS.join([SENTINEL, kind, name, item["long_name"], item["folder"], *info])
                )
            if not getattr(self, "truncate_all_listing", False) and (
                not getattr(self, "truncate_large_listing", False) or limit <= 4
            ):
                logs.append(_FS.join([SENTINEL, "LIST_END", kind, str(len(collection))]))

        # 2. Import table (impASC)
        imp_match = re.search(r'impASC\s+fname:="([^"]+)"', script)
        if imp_match:
            win_path = imp_match.group(1)
            local_path = (
                paths_mod.windows_to_wsl_path(win_path)
                if ":" in win_path or win_path.startswith("\\\\")
                else Path(win_path)
            )
            raw_lines = [
                ln.strip()
                for ln in local_path.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            headers = [h.strip() for h in raw_lines[0].split(",")]

            def cell(value: str) -> float | str:
                try:
                    return float(value)
                except ValueError:
                    return value

            data_rows = [[cell(v) for v in ln.split(",")] for ln in raw_lines[1:]]

            nb_match = re.search(r'newbook\s+name:="([^"]+)"', script)
            base_name = nb_match.group(1) if nb_match else "Book"
            self.book_counter += 1
            cleaned_name = re.sub(r"[^A-Za-z0-9_]", "", base_name) or "Book"
            real_short_name = f"{cleaned_name}{self.book_counter}"

            ln_match = re.search(r'page\.longname\$\s*=\s*"([^"]+)"', script)
            long_name = ln_match.group(1) if ln_match else real_short_name

            cols_data: list[dict[str, Any]] = [
                {
                    "long_name": hdr,
                    "units": "",
                    "comments": "",
                    "type": 4 if ci == 0 else 1,
                    "values": [row[ci] for row in data_rows],
                }
                for ci, hdr in enumerate(headers)
            ]
            self.workbooks[real_short_name] = {
                "long_name": long_name,
                "folder": self.active_folder,
                "rows": len(data_rows),
                "cols": cols_data,
                "sheet_name": Path(win_path.replace("\\", "/")).stem,
                "sheet_index": 1,
                "sheet_count": 1,
            }
            self.active_window = real_short_name
            nrows = len(data_rows)
            ncols = len(cols_data)
            mid = max(1, (nrows + 1) // 2)
            logs.append(
                _FS.join(
                    [
                        SENTINEL,
                        "IMPORT",
                        real_short_name,
                        long_name,
                        self.active_folder,
                        str(nrows),
                        str(ncols),
                        self.workbooks[real_short_name]["sheet_name"],
                        "1",
                        "1",
                    ]
                )
            )
            for ci, c in enumerate(cols_data, start=1):
                logs.append(
                    _FS.join(
                        [
                            SENTINEL,
                            "COL",
                            str(ci),
                            c["long_name"],
                            c["units"],
                            c["comments"],
                            str(c["type"]),
                        ]
                    )
                )
            if nrows >= 1 and ncols >= 2:
                logs.append(
                    _FS.join(
                        [
                            SENTINEL,
                            "SAMPLE",
                            "first",
                            "1",
                            str(cols_data[0]["values"][0]),
                            str(cols_data[1]["values"][0]),
                        ]
                    )
                )
                logs.append(
                    _FS.join(
                        [
                            SENTINEL,
                            "SAMPLE",
                            "mid",
                            str(mid),
                            str(cols_data[0]["values"][mid - 1]),
                            str(cols_data[1]["values"][mid - 1]),
                        ]
                    )
                )
                logs.append(
                    _FS.join(
                        [
                            SENTINEL,
                            "SAMPLE",
                            "last",
                            str(nrows),
                            str(cols_data[0]["values"][-1]),
                            str(cols_data[1]["values"][-1]),
                        ]
                    )
                )

        # 3a. Read-only worksheet metadata check
        if f"{SENTINEL}{_FS}WKS_META" in script:
            book = self.workbooks[self.active_window]
            sheet_names = list(book.get("sheet_names") or [book.get("sheet_name") or "Sheet1"])
            logs.append(_FS.join([SENTINEL, "WKS_META", self.active_window, str(len(sheet_names))]))
            for s_idx, s_name in enumerate(sheet_names, start=1):
                logs.append(_FS.join([SENTINEL, "SHEET", str(s_idx), s_name]))

        # 3. Edit worksheet
        if f"{SENTINEL}{_FS}WKS{_FS}" in script:
            book = self.workbooks[self.active_window]
            rows_before = book["rows"]
            sheet_names = list(book.get("sheet_names") or [book.get("sheet_name") or "Sheet1"])
            pa_match = re.search(r"page\.active\s*=\s*(\d+);", script)
            active_idx = int(pa_match.group(1)) if pa_match else 1
            active_sheet_name = (
                sheet_names[active_idx - 1]
                if 1 <= active_idx <= len(sheet_names)
                else sheet_names[0]
            )
            added = script.count("wks.addcol();")
            for _ in range(added):
                book["cols"].append(
                    {
                        "long_name": "Derived",
                        "units": "",
                        "comments": "",
                        "type": 1,
                        "values": [0.0] * book["rows"],
                    }
                )
            for m in re.finditer(r'col\((\d+)\)\[L\]\$\s*=\s*"([^"]*)"', script):
                idx = int(m.group(1)) - 1
                if 0 <= idx < len(book["cols"]):
                    book["cols"][idx]["long_name"] = m.group(2)
            for m in re.finditer(r"wks\.col(\d+)\.type\s*=\s*(\d+);", script):
                idx = int(m.group(1)) - 1
                if 0 <= idx < len(book["cols"]):
                    book["cols"][idx]["type"] = int(m.group(2))
            for m in re.finditer(r'col\(\$\(__nc\)\)\[L\]\$\s*=\s*"([^"]*)"', script):
                book["cols"][-1]["long_name"] = m.group(1)
            for m in re.finditer(r'col\(\$\(__nc\)\)\[U\]\$\s*=\s*"([^"]*)"', script):
                book["cols"][-1]["units"] = m.group(1)
            for m in re.finditer(r"wks\.col\s*=\s*__nc;\s*wks\.col\.type\s*=\s*(\d+);", script):
                book["cols"][-1]["type"] = int(m.group(1))

            for m in re.finditer(r"wks\.deleteRows\(\s*(\d+)\s*,\s*(\d+)\s*\);", script):
                r1, count = int(m.group(1)), int(m.group(2))
                actual_end = min(r1 + count - 1, book["rows"])
                if r1 <= actual_end:
                    for c in book["cols"]:
                        del c["values"][r1 - 1 : actual_end]
                    book["rows"] = len(book["cols"][0]["values"]) if book["cols"] else 0

            logs.append(
                _FS.join(
                    [
                        SENTINEL,
                        "WKS",
                        self.active_window,
                        str(book["rows"]),
                        str(len(book["cols"])),
                        str(rows_before),
                        active_sheet_name,
                        str(active_idx),
                    ]
                )
            )
            for ci, c in enumerate(book["cols"], start=1):
                logs.append(
                    _FS.join(
                        [
                            SENTINEL,
                            "COL",
                            str(ci),
                            c["long_name"],
                            c["units"],
                            c["comments"],
                            str(c["type"]),
                        ]
                    )
                )

        # 4. Compose figure
        if f"{SENTINEL}{_FS}COMPOSED" in script:
            self.graph_counter += 1
            gname = f"Graph{self.graph_counter}"
            self.active_window = gname
            ln_match = re.search(r'page\.longname\$\s*=\s*"([^"]+)"', script)
            long_name = ln_match.group(1) if ln_match else gname
            layers: dict[int, dict[str, Any]] = {}
            curr_layer = 1
            for line in script.splitlines():
                ls = re.search(r"layer\s+-s\s+(\d+);", line)
                if ls:
                    curr_layer = int(ls.group(1))
                    layers.setdefault(
                        curr_layer,
                        {
                            "left": 0.0,
                            "top": 0.0,
                            "width": 30.0,
                            "height": 30.0,
                            "fixed": 1,
                            "x_from": -5.0,
                            "x_to": 5.0,
                            "y_from": -0.5,
                            "y_to": 4.5,
                            "x_inc": 2.0,
                            "y_inc": 1.0,
                            "x_minor": 1,
                            "y_minor": 1,
                            "x_ticks": 10,
                            "y_ticks": 10,
                            "x_tl": 3.4,
                            "x_mtl": 2.0,
                            "y_tl": 3.4,
                            "y_mtl": 2.0,
                            "x_show": 1,
                            "y_show": 1,
                            "x_pt": 7.5,
                            "y_pt": 7.5,
                            "plots": [],
                            "plot_types": [],
                            "labels": {},
                        },
                    )
                gm = re.search(
                    r"layer\.left\s*=\s*([\d.-]+);\s*layer\.top\s*=\s*([\d.-]+);\s*layer\.width\s*=\s*([\d.-]+);\s*layer\.height\s*=\s*([\d.-]+);",
                    line,
                )
                if gm:
                    layers[curr_layer]["left"] = float(gm.group(1))
                    layers[curr_layer]["top"] = float(gm.group(2))
                    layers[curr_layer]["width"] = float(gm.group(3))
                    layers[curr_layer]["height"] = float(gm.group(4))
                pxy = re.search(
                    r"plotxy\s+iy:=\[([A-Za-z0-9_]+)\]1!\(([A-Z]+),([A-Z]+)\)\s+plot:=(\d+)",
                    line,
                )
                if pxy:
                    bk, xc, yc = pxy.group(1), pxy.group(2), pxy.group(3)
                    actual_y = self.inject_stale_dataset or f"{bk}_{yc}"
                    layers[curr_layer]["plots"].append(
                        (getattr(self, "inject_stale_x", None) or f"{bk}_{xc}", actual_y)
                    )
                    layers[curr_layer]["plot_types"].append(int(pxy.group(4)))

            logs.append(_FS.join([SENTINEL, "CREATED", gname]))
            self.graphs[gname] = {
                "long_name": long_name,
                "folder": self.active_folder,
                "width_mm": 180.0,
                "height_mm": 50.0,
                "layers": layers,
            }
            wu = mm_to_page_units(180.0, 3)
            hu = mm_to_page_units(50.0, 3)
            logs.append(
                _FS.join(
                    [
                        SENTINEL,
                        "COMPOSED",
                        gname,
                        long_name,
                        self.active_folder,
                        f"{wu:.2f}",
                        f"{hu:.2f}",
                        "3",
                        str(len(layers)),
                    ]
                )
            )
            for li, ldata in sorted(layers.items()):
                for pi, (x_ds, y_ds) in enumerate(ldata["plots"], start=1):
                    native_type = (
                        getattr(self, "inject_plot_type", None) or ldata["plot_types"][pi - 1]
                    )
                    book_ref, y_col = y_ds.rsplit("_", 1)
                    _, x_col = x_ds.rsplit("_", 1)
                    book_obj = self.workbooks.get(book_ref)
                    if book_obj is not None:
                        x_idx = ord(x_col.upper()) - ord("A")
                        y_idx = ord(y_col.upper()) - ord("A")
                        xs = book_obj["cols"][x_idx]["values"]
                        ys = book_obj["cols"][y_idx]["values"]
                        npts = len(xs)
                        mid = (npts - 1) // 2
                        logs.append(
                            _FS.join(
                                [
                                    SENTINEL,
                                    "BIND",
                                    str(li),
                                    str(pi),
                                    f'[{x_ds.rsplit(chr(95), 1)[0]}]Sheet1!{x_col}"X data"',
                                    f'[{book_ref}]Sheet1!{y_col}"Y data"',
                                    str(npts),
                                    str(xs[0]),
                                    str(ys[0]),
                                    str(xs[mid]),
                                    str(ys[mid]),
                                    str(xs[-1]),
                                    str(ys[-1]),
                                    str(native_type),
                                ]
                            )
                        )
                    else:
                        logs.append(
                            _FS.join(
                                [
                                    SENTINEL,
                                    "BIND",
                                    str(li),
                                    str(pi),
                                    x_ds,
                                    y_ds,
                                    "3",
                                    "0.0",
                                    "0.0",
                                    "1.0",
                                    "99.0",
                                    "2.0",
                                    "0.0",
                                    str(native_type),
                                ]
                            )
                        )

        # 5. Inspect graph
        if f"{SENTINEL}{_FS}PAGE" in script:
            g = self.graphs[self.active_window]
            wu = mm_to_page_units(g["width_mm"], 3)
            hu = mm_to_page_units(g["height_mm"], 3)
            logs.append(
                _FS.join(
                    [
                        SENTINEL,
                        "PAGE",
                        self.active_window,
                        g["long_name"],
                        g["folder"],
                        f"{wu:.2f}",
                        f"{hu:.2f}",
                        "3",
                        str(len(g["layers"])),
                    ]
                )
            )
            for li, ldata in sorted(g["layers"].items()):
                logs.append(
                    _FS.join(
                        [
                            SENTINEL,
                            "LAYER",
                            str(li),
                            str(ldata["left"]),
                            str(ldata["top"]),
                            str(ldata["width"]),
                            str(ldata["height"]),
                            str(ldata["fixed"]),
                            str(ldata["x_from"]),
                            str(ldata["x_to"]),
                            str(ldata["y_from"]),
                            str(ldata["y_to"]),
                            str(ldata["x_inc"]),
                            str(ldata["y_inc"]),
                            str(ldata["x_minor"]),
                            str(ldata["y_minor"]),
                            str(ldata["x_ticks"]),
                            str(ldata["y_ticks"]),
                            str(ldata["x_tl"]),
                            str(ldata["x_mtl"]),
                            str(ldata["y_tl"]),
                            str(ldata["y_mtl"]),
                            str(ldata["x_show"]),
                            str(ldata["y_show"]),
                            str(ldata["x_pt"]),
                            str(ldata["y_pt"]),
                        ]
                    )
                )
                for pi, (_x_ds, y_ds) in enumerate(ldata["plots"], start=1):
                    native_type = ldata.get("plot_types", [200] * len(ldata["plots"]))[pi - 1]
                    logs.append(
                        _FS.join([SENTINEL, "PLOTREF", str(li), str(pi), str(native_type), y_ds])
                    )
                allow_legend = "%B.type == 0" in script or "%B.type == 3" in script
                for lname, lobj in ldata["labels"].items():
                    obj_type = int(lobj.get("type", 2))
                    if obj_type == 3 and not allow_legend:
                        continue
                    logs.append(
                        _FS.join(
                            [
                                SENTINEL,
                                "LABEL",
                                str(li),
                                lname,
                                str(lobj["x"]),
                                str(lobj["y"]),
                                str(lobj["fsize"]),
                                str(lobj["rotate"]),
                                str(lobj["attach"]),
                            ]
                        )
                    )

            logs.append(_FS.join([SENTINEL, "INSPECT_END"]))

        if f"{SENTINEL}{_FS}PLOT{_FS}" in script and f"{SENTINEL}{_FS}PAGE" not in script:
            li_match = re.search(r"layer -s (\d+);", script)
            pi_match = re.search(r"range __dp = (\d+);", script)
            assert li_match and pi_match
            li, pi = int(li_match.group(1)), int(pi_match.group(1))
            layer = self.graphs[self.active_window]["layers"][li]
            x_ds, y_ds = layer["plots"][pi - 1]
            book_ref, y_col = y_ds.rsplit("_", 1)
            _, x_col = x_ds.rsplit("_", 1)
            book = self.workbooks[book_ref]
            xs = book["cols"][ord(x_col) - ord("A")]["values"]
            ys = book["cols"][ord(y_col) - ord("A")]["values"]
            mid = (len(xs) - 1) // 2
            typ = layer.get("plot_types", [200] * len(layer["plots"]))[pi - 1]
            logs.append(
                _FS.join(
                    [
                        SENTINEL,
                        "PLOT",
                        str(li),
                        str(pi),
                        x_ds,
                        y_ds,
                        str(len(xs)),
                        str(xs[0]),
                        str(ys[0]),
                        str(xs[mid]),
                        str(ys[mid]),
                        str(xs[-1]),
                        str(ys[-1]),
                        str(typ),
                    ]
                )
            )

        # 6. Style layers completion sentinel
        if f"{SENTINEL}{_FS}STYLED" in script:
            logs.append(_FS.join([SENTINEL, "STYLED", self.active_window]))

        # 7. pfit2l stage 1
        if f"{SENTINEL}{_FS}PFIT2L" in script:
            g = self.graphs[self.active_window]
            wu = mm_to_page_units(g["width_mm"], 3)
            hu = mm_to_page_units(g["height_mm"], 3)
            logs.append(
                _FS.join([SENTINEL, "PFIT2L", self.active_window, f"{wu:.2f}", f"{hu:.2f}", "3"])
            )

        # 8. Layer geometry readback for dy_mm
        if f"{SENTINEL}{_FS}LGEOM" in script:
            g = self.graphs[self.active_window]
            fs_esc = re.escape(_FS)
            for m in re.finditer(rf"LGEOM{fs_esc}(\d+){fs_esc}", script):
                li = int(m.group(1))
                ld = g["layers"][li]
                logs.append(
                    _FS.join(
                        [
                            SENTINEL,
                            "LGEOM",
                            str(li),
                            str(ld["y_from"]),
                            str(ld["y_to"]),
                            str(ld["height"]),
                        ]
                    )
                )

        # 9. Place labels & readback
        if f"{SENTINEL}{_FS}PLACE_PAGE" in script:
            logs.append(_FS.join([SENTINEL, "PLACE_PAGE", self.active_window]))
        if f"{SENTINEL}{_FS}LBLREAD" in script:
            g = self.graphs[self.active_window]
            curr_layer = 1
            for line in script.splitlines():
                ls = re.search(r"layer\s+-s\s+(\d+);", line)
                if ls:
                    curr_layer = int(ls.group(1))
                lm = re.search(
                    r"([A-Za-z_]\w*)\.attach\s*=\s*(\d+);\s*\1\.fsize\s*=\s*([\d.]+);\s*\1\.rotate\s*=\s*([\d.-]+);\s*\1\.x\s*=\s*([\d.-]+);\s*\1\.y\s*=\s*([\d.-]+);",
                    line,
                )
                if lm:
                    lname = lm.group(1)
                    drift = self.inject_label_drift_x if curr_layer >= 2 else 0.0
                    g["layers"][curr_layer]["labels"][lname] = {
                        "type": 2,
                        "attach": int(lm.group(2)),
                        "fsize": float(lm.group(3)),
                        "rotate": float(lm.group(4)),
                        "x": float(lm.group(5)) + drift,
                        "y": float(lm.group(6)),
                    }
            fs_esc = re.escape(_FS)
            for m in re.finditer(rf"LBLREAD{fs_esc}(\d+){fs_esc}([A-Za-z_]\w*){fs_esc}", script):
                li = int(m.group(1))
                lname = m.group(2)
                lobj = g["layers"][li]["labels"][lname]
                logs.append(
                    _FS.join([SENTINEL, "LBLREAD", str(li), lname, str(lobj["x"]), str(lobj["y"])])
                )

        # 10. Merge graphs
        if f"{SENTINEL}{_FS}MERGED" in script:
            self.graph_counter += 1
            gname = f"Graph{self.graph_counter}"
            ln_match = re.search(r'page\.longname\$\s*=\s*"([^"]+)"', script)
            long_name = ln_match.group(1) if ln_match else gname
            wu = mm_to_page_units(180.0, 3)
            hu = mm_to_page_units(60.0, 3)
            self.graphs[gname] = {
                "long_name": long_name,
                "folder": self.active_folder,
                "width_mm": 180.0,
                "height_mm": 60.0,
                "layers": dict(self.graphs["Graph1"]["layers"]),
            }
            self.active_window = gname
            logs.append(
                _FS.join(
                    [
                        SENTINEL,
                        "MERGED",
                        gname,
                        long_name,
                        self.active_folder,
                        f"{wu:.2f}",
                        f"{hu:.2f}",
                        "3",
                        "2",
                    ]
                )
            )

        # 11 & 12. Export graph (preview & final figure)
        exp_match = re.search(
            r'expgraph\s+-sw\s+type:=(png|pdf)\s+filename:="([^"]+)"\s+overwrite:=replace\s+path:="([^"]+)"',
            script,
            re.IGNORECASE,
        )
        if exp_match:
            fmt = exp_match.group(1).lower()
            stem = exp_match.group(2)
            out_dir_win = exp_match.group(3)
            out_dir_local = (
                paths_mod.windows_to_wsl_path(out_dir_win)
                if (":" in out_dir_win or out_dir_win.startswith("\\\\"))
                else Path(out_dir_win)
            )
            out_file = out_dir_local / f"{stem}.{fmt}"
            if fmt == "png":
                w_match = re.search(r"tr1\.Width:=(\d+)", script)
                px_w = int(w_match.group(1)) if w_match else 1200
                px_h = max(1, round(px_w * 50.0 / 180.0))
                out_file.write_bytes(_make_minimal_png(px_w, px_h, (255, 255, 255)))
            else:
                out_file.write_bytes(b"%PDF-1.4\n%%EOF\n")

        if f"{SENTINEL}{_FS}EXPORT" in script:
            g = self.graphs[self.active_window]
            wu = mm_to_page_units(g["width_mm"], 3)
            hu = mm_to_page_units(g["height_mm"], 3)
            logs.append(
                _FS.join([SENTINEL, "EXPORT", self.active_window, f"{wu:.2f}", f"{hu:.2f}", "3"])
            )

        return {
            "ok": True,
            "log": "\n".join(logs) + ("\n" if logs else ""),
            "elapsed_ms": 2.5,
            "active_window": self.active_window,
        }


def _install_mock_staging_path_map(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
) -> None:
    """On non-WSL Linux runners, map *root* <-> a synthetic Windows path for mock Origin I/O."""
    if paths_mod.is_windows() or paths_mod.is_wsl():
        return
    fake_win_root = r"C:\omcp_mock_tmp"
    fake_win_lower = fake_win_root.lower()
    real_root = root.resolve()
    orig_to_win = paths_mod.wsl_to_windows_path
    orig_to_wsl = paths_mod.windows_to_wsl_path

    def _to_win(path: str | Path, *, use_wslpath: bool = True) -> str:
        try:
            rel = Path(str(path)).resolve().relative_to(real_root)
            parts = str(rel).replace("/", "\\")
            return f"{fake_win_root}\\{parts}" if parts and parts != "." else fake_win_root
        except ValueError:
            return orig_to_win(path, use_wslpath=use_wslpath)

    def _to_wsl(path: str | Path, *, use_wslpath: bool = True) -> Path:
        raw = str(path).replace("/", "\\")
        raw_lower = raw.lower()
        if raw_lower == fake_win_lower or raw_lower.startswith(f"{fake_win_lower}\\"):
            rest = raw[len(fake_win_root) :].lstrip("\\").replace("\\", "/")
            return real_root / rest if rest else real_root
        return orig_to_wsl(path, use_wslpath=use_wslpath)

    monkeypatch.setattr(paths_mod, "wsl_to_windows_path", _to_win)
    monkeypatch.setattr(paths_mod, "windows_to_wsl_path", _to_wsl)


@pytest.fixture
def mock_bridge_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    _install_mock_staging_path_map(monkeypatch, tmp_path)
    hs_path = tmp_path / "bridge.json"
    runtime = StrictMockOriginRuntime()
    dispatcher = ThreadPumpDispatcher(tick_interval_s=0.01)
    server = OriginBridgeServer(
        runtime=runtime,
        dispatcher=dispatcher,
        port=0,
        handshake_path=hs_path,
    )
    server.start()
    client = OriginBridgeClient(handshake_path=hs_path, heartbeat_timeout_s=1.0)
    try:
        yield client, runtime, dispatcher, server, hs_path
    finally:
        dispatcher.resume()
        server.stop()


def _call_mcp_tool(mcp: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Invoke a registered FastMCP tool through its real JSON/Pydantic dispatch layer."""
    result = asyncio.run(mcp.call_tool(name, args))
    # FastMCP 1.x returns list[TextContent] or (list[TextContent], structured_dict)
    content_blocks = result[0] if isinstance(result, tuple) else result
    text = getattr(content_blocks[0], "text", "")
    parsed: dict[str, Any] = json.loads(text)
    return parsed


def test_fastmcp_exposes_exact_12_tools_and_call_tool_error_boundary(
    mock_bridge_env: Any,
    tmp_path: Path,
) -> None:
    """M8 + H9 + M6 + L2: Test FastMCP call_tool deserialization and structured error wrapping."""
    client, _runtime, *_ = mock_bridge_env
    mcp = create_server(client=client)
    tools = asyncio.run(mcp.list_tools())
    registered = {t.name for t in tools}
    assert len(tools) == 12
    assert registered == set(TOOL_NAMES)
    for tool in tools:
        props = tool.inputSchema.get("properties", {})
        assert "target" in props, f"{tool.name} missing target parameter"
        if tool.name == "origin_status":
            assert "select" in props
            assert "clear_selection" in props
            assert "stop_bridge" not in props

    # Real FastMCP call_tool success: list project with `|` in Long Names (H10)
    listing_resp = _call_mcp_tool(mcp, "origin_list_project", {})
    assert listing_resp["ok"] is True
    assert listing_resp["data"]["graphs"][0]["long_name"] == "SeedGraph | Summary"
    assert listing_resp["data"]["workbooks"][0]["long_name"] == "Fe DOS | 0V vs 1V"

    # H9: Invalid hex color returns structured INVALID_REQUEST envelope (no raw ValueError!)
    bad_color = _call_mcp_tool(
        mcp,
        "origin_style_layers",
        {
            "graph_name": "Graph1",
            "layers": [{"layer_index": 1, "curves": [{"plot_index": 1, "color_hex": "red"}]}],
        },
    )
    assert bad_color["ok"] is False
    assert bad_color["error"]["code"] == "INVALID_REQUEST"

    # M6: Duplicate layer_index returns structured INVALID_REQUEST
    dup_layer = _call_mcp_tool(
        mcp,
        "origin_compose_figure",
        {
            "layers": [
                {"layer_index": 1, "left_mm": 10, "top_mm": 10, "width_mm": 20, "height_mm": 20},
                {"layer_index": 1, "left_mm": 35, "top_mm": 10, "width_mm": 20, "height_mm": 20},
            ]
        },
    )
    assert dup_layer["ok"] is False
    assert dup_layer["error"]["code"] == "INVALID_REQUEST"

    # C6: Overlapping delete_rows returns structured INVALID_REQUEST
    overlap = _call_mcp_tool(
        mcp,
        "origin_edit_worksheet",
        {
            "book_name": "FeDOS1",
            "delete_rows": [{"start_row": 1, "end_row": 3}, {"start_row": 2, "end_row": 4}],
        },
    )
    assert overlap["ok"] is False
    assert overlap["error"]["code"] == "INVALID_REQUEST"

    # L2: Mismatched export extension (fmt="pdf" to .png) returns INVALID_REQUEST
    bad_ext = _call_mcp_tool(
        mcp,
        "origin_export_figure",
        {
            "graph_name": "Graph1",
            "output_path": str(tmp_path / "wrong.png"),
            "fmt": "pdf",
        },
    )
    assert bad_ext["ok"] is False
    assert bad_ext["error"]["code"] == "INVALID_REQUEST"

    # C8 + M6: Non-existent graph fails active-page verification instead of exporting Graph1
    missing_graph = _call_mcp_tool(
        mcp,
        "origin_inspect_graph",
        {"graph_name": "GraphDoesNotExist"},
    )
    assert missing_graph["ok"] is False
    assert missing_graph["error"]["code"] == "LABTALK_RUNTIME_ERROR"

    # ok=False from Origin propagates as LABTALK_RUNTIME_ERROR across tools
    _runtime.force_ok_false = True
    try:
        with pytest.raises(OriginMCPError) as exc1:
            impl.origin_list_project(client)
        assert exc1.value.code == ErrorCode.LABTALK_RUNTIME_ERROR
        with pytest.raises(OriginMCPError) as exc2:
            impl.origin_style_layers(
                client,
                graph_name="Graph1",
                layers=[LayerStyleSpec(layer_index=1)],
            )
        assert exc2.value.code == ErrorCode.LABTALK_RUNTIME_ERROR
    finally:
        _runtime.force_ok_false = False


def test_all_12_tools_end_to_end_with_strict_mock(
    mock_bridge_env: Any,
    tmp_path: Path,
) -> None:
    client, runtime, _dispatcher, _server, _hs_path = mock_bridge_env
    staging_root = tmp_path / "staging"

    # 1. origin_status
    st = impl.origin_status(client)
    assert st.connected is True
    assert st.origin_version == "10.40"

    # 2. origin_list_project (with `|` in Long Names — H10)
    listing = impl.origin_list_project(client)
    assert listing.graphs[0].long_name == "SeedGraph | Summary"
    assert listing.workbooks[0].long_name == "Fe DOS | 0V vs 1V"

    # 3. origin_inspect_graph (uses doc -e G type 2||3 for text+legend, %A = xof(%C), GetSize)
    insp = impl.origin_inspect_graph(client, graph_name="Graph1")
    assert insp.nlayers == 2
    assert insp.datasets[0].y_dataset == "FeDOS1_B"
    assert any(lbl.name == "legend" for lbl in insp.labels)

    # 4. origin_import_table with pure Chinese filename (H3) and `|` in header (H10)
    csv_path = tmp_path / "电输运.csv"
    csv_path.write_text(
        "|E - E_F|,DOS | 0V,DOS | 1V\n-5.0,0.1,0.2\n0.0,2.4,2.8\n5.0,0.3,0.4\n",
        encoding="utf-8",
    )
    imp = impl.origin_import_table(
        client,
        source_path=str(csv_path),
        folder="/DOS/Import",
        book_name="NiDOS",
        long_name="Ni | DOS",
        staging_root=staging_root,
    )
    assert imp.short_name == "NiDOS1"
    assert imp.long_name == "Ni | DOS"
    assert imp.sheet_name == "staged_file"
    assert imp.sheet_index == 1
    assert imp.sheet_count == 1
    assert imp.columns[0].long_name == "|E - E_F|"
    assert imp.columns[1].long_name == "DOS | 0V"
    assert imp.rows == 3
    assert imp.sample_points[1].y == pytest.approx(2.4)
    assert list(staging_root.iterdir()) == []
    assert [c.designation for c in imp.columns] == ["X", "Y", "Y"]
    partial_csv = tmp_path / "mixed.csv"
    partial_csv.write_text("X,Y\n0,0\n1,1\n2,missing\n3,3\n4,\n")
    partial = impl.origin_import_table(
        client,
        source_path=str(partial_csv),
        staging_root=staging_root,
        book_name="Ti Specimen",
    )
    assert partial.long_name == "Ti Specimen"
    assert partial.short_name != "Ti Specimen"
    assert [(p.x, p.y) for p in partial.sample_points] == [(0, 0), (2, None), (4, None)]

    # 5. origin_edit_worksheet: H1 designation codes + C6 valid wdelrows + actual rows_deleted
    edited = impl.origin_edit_worksheet(
        client,
        book_name="NiDOS1",
        derived_columns=[
            DerivedColumnSpec(
                formula="col(B) * 1000",
                long_name="NoteCol",
                units="mStates/eV",
                designation="Label",
            )
        ],
        column_metadata=[
            ColumnMetadataSpec(column="C", designation="Disregard"),
        ],
        delete_rows=[RowRangeSpec(start_row=2, end_row=3)],
    )
    assert edited.cols == 4
    assert edited.rows == 1
    assert edited.rows_deleted == 2
    assert edited.columns[2].designation == "Disregard"
    assert edited.columns[3].designation == "Label"
    # H1: Disregard == 2, Label == 5
    assert runtime.workbooks["NiDOS1"]["cols"][2]["type"] == 2
    assert runtime.workbooks["NiDOS1"]["cols"][3]["type"] == 5
    assert "wks.deleteRows(2, 2);" in runtime.executed_scripts[-1]

    # 6. origin_compose_figure including explicit non-default x_col="D" (C7)
    composed = impl.origin_compose_figure(
        client,
        folder="/DOS/Figures",
        long_name="FigS1_DOS",
        layers=[
            LayerComposeSpec(
                layer_index=1,
                left_mm=12.0,
                top_mm=5.6,
                width_mm=33.0,
                height_mm=33.0,
                plots=[
                    PlotBindingSpec(
                        book_short_name="FeDOS1",
                        x_col="A",
                        y_col="B",
                        expected_x_first=-5.0,
                        expected_y_mid=3.2,
                    )
                ],
            ),
            LayerComposeSpec(
                layer_index=2,
                left_mm=50.0,
                top_mm=5.6,
                width_mm=33.0,
                height_mm=33.0,
                plots=[
                    PlotBindingSpec(
                        book_short_name="FeDOS1",
                        x_col="D",
                        y_col="C",
                        expected_x_first=-10.0,
                        expected_x_last=10.0,
                        expected_y_mid=3.5,
                    )
                ],
            ),
        ],
    )
    assert composed.nlayers == 2
    assert composed.verified_bindings[1].x_col == "D"
    assert (
        "plotxy iy:=[FeDOS1]1!(D,C) plot:=200 ogl:=[%(__gn$)]2! legend:=0;"
        in runtime.executed_scripts[-1]
    )

    # 7. origin_style_layers (H2: no layer.x2.show, checks STYLED sentinel)
    styled = impl.origin_style_layers(
        client,
        graph_name=composed.short_name,
        layers=[
            LayerStyleSpec(
                layer_index=1,
                x_from=-5.0,
                x_to=5.0,
                x_inc=2.0,
                x_minor_ticks=1,
                y_from=-0.5,
                y_to=4.5,
                y_inc=1.0,
                y_minor_ticks=1,
                curves=[CurveStyleSpec(plot_index=1, color_hex="#1A73E8", width_pt=1.05)],
                remove_default_titles=True,
            )
        ],
        check_corner_minor_ticks=True,
    )
    assert styled.styled_layers == [1]
    assert all(c.lands_on_minor_tick for c in styled.corner_tick_checks)

    # 8. origin_place_labels: H4 special chars (`;`, `-`, `//`, `"pfit2l"`) + isolated Stage 1
    scripts_before = len(runtime.executed_scripts)
    placed = impl.origin_place_labels(
        client,
        graph_name="Graph1",
        run_pfit2l_first=True,
        labels=[
            LabelSpec(
                layer_index=1,
                name="xT1",
                text="BCC Fe; -5 eV // run pfit2l later",
                x=0.0,
                dy_mm=5.5,
            ),
            LabelSpec(layer_index=2, name="xT2", text="-5 eV", x=0.0, dy_mm=5.5),
        ],
    )
    assert placed.pfit2l_executed is True
    assert placed.round_trips == 4
    new_scripts = runtime.executed_scripts[scripts_before:]
    assert "label -s -n xT1 _;" in new_scripts[1]
    assert "pfit2l margin:=" not in new_scripts[1]
    assert "pfit2l margin:=tight;" in new_scripts[2]
    assert "label -s" not in new_scripts[2]
    assert "pfit2l margin:=" not in new_scripts[-1]
    assert "label -s -n xT1 _;" in new_scripts[-1]
    assert 'xT1.text$ = "BCC Fe; -5 eV // run pfit2l later";' in new_scripts[-1]

    # Verify origin_inspect_graph reads back both text labels (type 2) AND legend (type 3) (N3)
    insp2 = impl.origin_inspect_graph(client, graph_name="Graph1")
    assert {"legend", "xT1", "xT2"}.issubset({lbl.name for lbl in insp2.labels})

    # 9. origin_merge_graphs
    merged = impl.origin_merge_graphs(
        client,
        graph_names=["Graph1", composed.short_name],
        folder="/DOS/Merged",
        long_name="Merged_Fig",
    )
    assert merged.keep_sources is True
    assert "keep:=1" in runtime.executed_scripts[-1]
    assert "+char(10)$+" in runtime.executed_scripts[-1]

    # 10. origin_render_preview
    preview_out = tmp_path / "preview.png"
    prev = impl.origin_render_preview(
        client,
        graph_name="Graph1",
        output_path=str(preview_out),
        max_width_px=1200,
        staging_root=staging_root,
    )
    assert Path(prev.image_path).is_file()
    assert prev.pixel_width == 1200

    # 11. origin_export_figure (PNG has dpi; PDF has dpi=None — L2)
    png_out = tmp_path / "final.png"
    exp_png = impl.origin_export_figure(
        client,
        graph_name="Graph1",
        output_path=str(png_out),
        dpi=300,
        staging_root=staging_root,
    )
    assert exp_png.format == "png"
    assert exp_png.dpi == 300

    pdf_out = tmp_path / "final.pdf"
    exp_pdf = impl.origin_export_figure(
        client,
        graph_name="Graph1",
        output_path=str(pdf_out),
        fmt="pdf",
        staging_root=staging_root,
    )
    assert exp_pdf.format == "pdf"
    assert exp_pdf.dpi is None
    assert Path(exp_pdf.output_path).read_bytes().startswith(b"%PDF")

    # 12. origin_run_labtalk
    lt_ok = impl.origin_run_labtalk(client, script='type "clean";')
    assert lt_ok.ok is True
    assert runtime.saved_project_calls == 0


def test_preview_sanitizes_graph_name_and_prunes_cache(
    mock_bridge_env: Any,
    tmp_path: Path,
) -> None:
    """Path-traversal graph names stay inside cache dir and old PNGs prune to <=50."""
    client, runtime, *_ = mock_bridge_env
    staging_root = tmp_path / "staging"
    cache_dir = tmp_path / "preview_cache"
    cache_dir.mkdir()
    for i in range(55):
        (cache_dir / f"old_{i:02d}.png").write_bytes(_make_minimal_png(4, 4, (0, 0, 0)))

    runtime.graphs["../evil"] = runtime.graphs["Graph1"]
    prev = impl.origin_render_preview(
        client,
        graph_name="../evil",
        output_path=None,
        max_width_px=400,
        staging_root=staging_root,
        preview_cache_dir=cache_dir,
    )
    out_p = Path(prev.image_path)
    assert out_p.parent == cache_dir
    assert ".." not in out_p.name
    assert len(list(cache_dir.glob("*.png"))) <= 50


def test_binding_mismatch_and_label_drift_guards(mock_bridge_env: Any) -> None:
    """Stale dataset binding mismatch and rightward label drift raise structured errors."""
    client, runtime, *_ = mock_bridge_env
    runtime.inject_stale_dataset = "FeDOS_B"
    with pytest.raises(OriginMCPError) as exc_info:
        impl.origin_compose_figure(
            client,
            layers=[
                LayerComposeSpec(
                    layer_index=1,
                    left_mm=10.0,
                    top_mm=10.0,
                    width_mm=30.0,
                    height_mm=30.0,
                    plots=[PlotBindingSpec(book_short_name="FeDOS1", y_col="B")],
                )
            ],
        )
    assert exc_info.value.code == ErrorCode.DATA_BINDING_MISMATCH
    assert exc_info.value.details["mismatches"][0]["actual"] == "FeDOS_B"

    runtime.inject_stale_dataset = None
    runtime.inject_stale_x = "OtherBook_A"
    args = {
        "layers": [
            {
                "layer_index": 1,
                "left_mm": 10,
                "top_mm": 10,
                "width_mm": 30,
                "height_mm": 30,
                "plots": [{"book_short_name": "FeDOS1", "y_col": "B"}],
            }
        ]
    }
    failed = _call_mcp_tool(create_server(client=client), "origin_compose_figure", args)
    mismatch = failed["error"]["details"]["mismatches"][0]
    assert mismatch["expected"] == "FeDOS1_A"
    assert mismatch["actual"] == "OtherBook_A"
    runtime.inject_stale_x = None
    runtime.inject_label_drift_x = 1.75
    with pytest.raises(OriginMCPError) as drift_exc:
        impl.origin_place_labels(
            client,
            graph_name="Graph1",
            labels=[
                LabelSpec(layer_index=1, name="leg1", text="0 V", x=2.8, y=4.0),
                LabelSpec(layer_index=2, name="leg2", text="0 V", x=2.8, y=0.5),
            ],
            drift_tolerance=1e-3,
        )
    assert drift_exc.value.code == ErrorCode.LABEL_DRIFT_DETECTED
    drifted = drift_exc.value.details["drifted"]
    assert len(drifted) == 1
    assert drifted[0]["name"] == "leg2"
    assert drifted[0]["dx"] == pytest.approx(1.75)


def test_labtalk_mcp_dispatch_is_error_and_syntax_guard(
    mock_bridge_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify FastMCP wire isError for ok=True, ok=False abort, and LT012 static-guard block."""
    client, runtime, *_ = mock_bridge_env
    executed: list[str] = []

    def _execute(script: str, **kwargs: Any) -> dict[str, Any]:
        executed.append(script)
        if "fail_here" in script:
            return {
                "ok": False,
                "log": "before",
                "elapsed_ms": 2.0,
                "active_window": "Graph1",
                "failed_line": 2,
                "failed_command": 'type "fail_here";',
            }
        return {"ok": True, "log": "ok", "elapsed_ms": 2.0, "active_window": "Graph1"}

    monkeypatch.setattr(runtime, "run_labtalk", _execute)
    mcp = create_server(client=client)

    unsafe_script = 'page.kar=1;\nlabel "Wildcard\nUse /* dir";\npage.height=756;'
    fail_script = 'type "before";\ntype "fail_here";\ntype "after";'
    ok_script = 'type "clean";'

    async def dispatch() -> None:
        async with create_connected_server_and_client_session(mcp._mcp_server) as session:
            bad_compose = await session.call_tool("origin_compose_figure", {"layers": []})
            assert bad_compose.isError is True
            assert bad_compose.structuredContent is not None
            assert bad_compose.structuredContent["error"]["code"] == "INVALID_REQUEST"
            # 1. Static guard LT012 blocks before hitting Origin (isError=True, executed==[])
            unsafe = await session.call_tool("origin_run_labtalk", {"script": unsafe_script})
            assert unsafe.isError is True
            assert isinstance(unsafe.content[0], TextContent)
            u_body = json.loads(unsafe.content[0].text)
            assert u_body["error"]["code"] == "LABTALK_SYNTAX_ERROR"
            assert [(i["rule_id"], i["line"]) for i in u_body["error"]["details"]["issues"]] == [
                ("LT012", 4)
            ]
            assert executed == []

            # 2. Clean script succeeds (isError=False)
            clean = await session.call_tool("origin_run_labtalk", {"script": ok_script})
            assert clean.isError is False
            assert isinstance(clean.content[0], TextContent)
            c_body = json.loads(clean.content[0].text)
            assert c_body["ok"] is True
            assert c_body["data"]["static_guard_bypassed"] is False

            # 3. Runtime abort (ok=False) preserves isError=True wire flag
            failed = await session.call_tool("origin_run_labtalk", {"script": fail_script})
            assert failed.isError is True
            assert isinstance(failed.content[0], TextContent)
            f_body = json.loads(failed.content[0].text)
            assert f_body["error"]["code"] == "LABTALK_RUNTIME_ERROR"
            assert f_body["error"]["details"]["failed_line"] == 2

    asyncio.run(dispatch())


def test_native_plot_kind_and_same_y_different_x(
    mock_bridge_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, runtime, *_ = mock_bridge_env
    result = impl.origin_compose_figure(
        client,
        layers=[
            LayerComposeSpec(
                layer_index=1,
                left_mm=10,
                top_mm=10,
                width_mm=30,
                height_mm=30,
                plots=[
                    PlotBindingSpec(
                        book_short_name="FeDOS1",
                        x_col="A",
                        y_col="B",
                        plot_kind="line",
                        expected_x_first=-5,
                    ),
                    PlotBindingSpec(
                        book_short_name="FeDOS1",
                        x_col="D",
                        y_col="B",
                        plot_kind="scatter",
                        expected_x_first=-10,
                    ),
                ],
            )
        ],
    )
    assert [(x.x_col, x.y_col, x.native_plot_type) for x in result.verified_bindings] == [
        ("A", "B", 200),
        ("D", "B", 201),
    ]
    assert "range -wx __rx = 2" in runtime.executed_scripts[-1]
    assert "range -wy __ry = 2" in runtime.executed_scripts[-1]
    inspected = impl.origin_inspect_graph(client, graph_name=result.short_name)
    assert [(x.x_col, x.y_col, x.native_plot_type) for x in inspected.datasets] == [
        ("A", "B", 200),
        ("D", "B", 201),
    ]
    original = runtime.run_labtalk

    def shapes(script: str, **kwargs: Any) -> dict[str, Any]:
        def mk(*parts: object) -> str:
            return _FS.join([SENTINEL, *(str(p) for p in parts)])

        if _FS + "PAGE" + _FS in script:
            response = original(script, **kwargs)
            records = [
                line
                for line in response["log"].splitlines()
                if _FS + "PLOTREF" + _FS not in line and _FS + "INSPECT_END" not in line
            ]
            records += [
                mk("PLOTREF", 1, 1, 200, '[Book_1]"Sheet!quoted"!Y_2"Long"'),
                mk("PLOTREF", 1, 2, 206, "FeDOS1_B"),
                mk("PLOTREF", 1, 3, 243, "FeDOS1_C"),
                mk("PLOTREF", 1, 4, 220, '[RealMatrix]"Layer!1"!1'),
                mk("PLOTREF", 1, 5, 242, "[??]!CustomMatrix"),
                mk("PLOTREF", 1, 6, 201, "FeDOS1_B"),
                mk("INSPECT_END"),
            ]
            response["log"] = "\n".join(records)
            return dict(response)
        pi = re.search(r"range __dp = (\d+);", script)
        if "MATRIXCELL" in script:
            log = mk("MATRIXCELL", 2, 2, 0, 1, 2)
        elif "MATRIXVM" in script:
            assert "vmatrix __vm = CustomMatrix;" in script
            log = mk("MATRIXVM", 2, 2, 0, 1, 2)
        elif pi:
            n = int(pi.group(1))
            if n == 1:
                log = mk(
                    "PLOT",
                    1,
                    1,
                    '[Book_1]"Sheet!quoted"!X1"Long"',
                    '[Book_1]"Sheet!quoted"!Y_2"Long"',
                    3,
                    0,
                    2,
                    1,
                    3,
                    2,
                    4,
                    200,
                )
            elif n == 2:
                log = mk("PLOTY", 1, 2, "FeDOS1_B", 3, 0, 2)
            elif n == 3:
                log = mk(
                    "PLOT", 1, 3, "FeDOS1_A", "FeDOS1_B", 3, 0, 2, 1, 3, 2, 4, 243, "FeDOS1_C", 0
                )
            else:
                log = mk("PLOT", 1, 6, "FeDOS1_A", "FeDOS1_B", 3, 0, 2, 1, 3, 2, 4)
        else:
            return dict(original(script, **kwargs))
        return {"ok": True, "log": log, "active_window": runtime.active_window, "elapsed_ms": 1.0}

    with monkeypatch.context() as ctx:
        ctx.setattr(runtime, "run_labtalk", shapes)
        response = _call_mcp_tool(
            create_server(client=client), "origin_inspect_graph", {"graph_name": result.short_name}
        )
        info = response["data"]
        assert not info["complete"] and len(info["warnings"]) == 3
        d = info["datasets"]
        assert d[0]["x_dataset"] == "Book_1_X1" and d[0]["y_dataset"] == "Book_1_Y_2"
        assert d[0]["samples"][0]["x"] == 0 and d[0]["sample_readback_complete"]
        assert d[1]["data_kind"] == "y" and not d[1]["sample_readback_complete"]
        assert d[1]["samples"][0]["y"] == 0
        assert d[2]["data_kind"] == "xyz" and not d[2]["sample_readback_complete"]
        assert d[2]["samples"][0]["z"] == 0
        assert d[3]["book_short_name"] == "RealMatrix" and d[3]["sample_readback_complete"]
        assert d[4]["data_kind"] == "matrix" and d[4]["sample_readback_complete"]
        assert d[5]["native_plot_type"] == 201 and not d[5]["sample_readback_complete"]
    inferred = impl.origin_compose_figure(
        client,
        template="scatter",
        layers=[
            LayerComposeSpec(
                layer_index=1,
                left_mm=10,
                top_mm=10,
                width_mm=30,
                height_mm=30,
                plots=[PlotBindingSpec(book_short_name="FeDOS1", y_col="B")],
            )
        ],
    )
    assert inferred.verified_bindings[0].native_plot_type == 201
    layers: list[dict[str, Any]] = [
        {
            "layer_index": 1,
            "left_mm": 10,
            "top_mm": 10,
            "width_mm": 30,
            "height_mm": 30,
            "plots": [{"book_short_name": "FeDOS1", "y_col": "B"}],
        }
    ]
    mcp = create_server(client=client)
    for suffix in ("", ".otp", ".OTPU"):
        for template, native in (("ScAtTeR", 201), ("BAR", 215)):
            resp = _call_mcp_tool(
                mcp, "origin_compose_figure", {"layers": layers, "template": template + suffix}
            )
            assert resp["data"]["verified_bindings"][0]["native_plot_type"] == native
        for template in ("box", "hist", "polar_bar", "polarthetarbar"):
            n = len(runtime.executed_scripts)
            resp = _call_mcp_tool(
                mcp, "origin_compose_figure", {"layers": layers, "template": template + suffix}
            )
            assert resp["error"]["code"] == "INVALID_REQUEST"
            assert len(runtime.executed_scripts) == n
        layers[0]["plots"][0]["plot_kind"] = "bar"
        resp = _call_mcp_tool(
            mcp, "origin_compose_figure", {"layers": layers, "template": "ORIGIN" + suffix}
        )
        assert resp["ok"] and "win -t p bar;" in runtime.executed_scripts[-1]
        del layers[0]["plots"][0]["plot_kind"]
    runtime.inject_plot_type = 200
    with pytest.raises(OriginMCPError) as exc:
        impl.origin_compose_figure(
            client,
            template="scatter",
            layers=[
                LayerComposeSpec(
                    layer_index=1,
                    left_mm=10,
                    top_mm=10,
                    width_mm=30,
                    height_mm=30,
                    plots=[PlotBindingSpec(book_short_name="FeDOS1", y_col="B")],
                )
            ],
        )
    assert exc.value.code == ErrorCode.DATA_BINDING_MISMATCH
    assert exc.value.details["mismatches"][0]["reason"] == "plot_type_mismatch"
    runtime.inject_plot_type = None

    original_run = runtime.run_labtalk

    def partial_creation(script: str, **kwargs: Any) -> dict[str, Any]:
        result = original_run(script, **kwargs)
        if "COMPOSED" in script:
            graph_name = result["active_window"]
            bind = next(line for line in result["log"].splitlines() if _FS + "BIND" + _FS in line)
            result["log"] = _FS.join([SENTINEL, "CREATED", graph_name]) + "\n" + bind
        return dict(result)

    monkeypatch.setattr(runtime, "run_labtalk", partial_creation)
    partial = _call_mcp_tool(mcp, "origin_compose_figure", {"layers": layers})
    assert partial["error"]["code"] == "LABTALK_RUNTIME_ERROR"
    details = partial["error"]["details"]
    assert details["graph_name"] == runtime.active_window
    assert details["completed_bindings"] == 1
    assert details["verified_bindings"][0]["y_dataset"] == "FeDOS1_B"

    def failed_creation(script: str, **kwargs: Any) -> dict[str, Any]:
        result = partial_creation(script, **kwargs)
        result["ok"] = False
        return result

    monkeypatch.setattr(runtime, "run_labtalk", failed_creation)
    partial = _call_mcp_tool(mcp, "origin_compose_figure", {"layers": layers})
    assert partial["error"]["details"]["completed_bindings"] == 1
    assert len(partial["error"]["details"]["verified_bindings"]) == 1

    def no_bridge(*args: Any, **kwargs: Any) -> Any:
        raise OriginMCPError(code, "original message", hint="original hint")

    for code in (ErrorCode.BRIDGE_UNREACHABLE, ErrorCode.ORIGIN_UI_BLOCKED, ErrorCode.TIMEOUT):
        monkeypatch.setattr(impl, "_run_and_check", no_bridge)
        failure = _call_mcp_tool(mcp, "origin_compose_figure", {"layers": layers})
        assert failure["error"]["code"] == code
        assert failure["error"]["message"] == "original message"
        assert failure["error"]["hint"] == "original hint"


def test_paged_project_listing_recovers_truncated_capture(mock_bridge_env: Any) -> None:
    import copy

    client, runtime, *_ = mock_bridge_env
    for i in range(35):
        runtime.workbooks[f"ExtraBook{i}"] = copy.deepcopy(runtime.workbooks["FeDOS1"])
        runtime.graphs[f"ExtraGraph{i}"] = copy.deepcopy(runtime.graphs["Graph1"])
    runtime.truncate_large_listing = True
    result = impl.origin_list_project(client)
    assert result.complete and result.graph_count == len(runtime.graphs) == 36
    assert result.workbook_count == len(runtime.workbooks) == 36
    assert {x.short_name for x in result.workbooks} == set(runtime.workbooks)
    runtime.truncate_all_listing = True
    failed = _call_mcp_tool(create_server(client=client), "origin_list_project", {})
    assert not failed["ok"]
    assert failed["error"]["code"] == "LABTALK_RUNTIME_ERROR"
    assert "incomplete" in failed["error"]["message"]


def test_origin_edit_worksheet_bulk_write_and_sheet_validation(
    mock_bridge_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In-place 821-row A:C write preserves curve refs, sheet targeting, and tail policies."""
    client, runtime, *_ = mock_bridge_env
    # Seed Book24 with 900 rows across A:D and a graph curve binding referencing Book24.
    runtime.workbooks["Book24"] = {
        "long_name": "MD Curve Data",
        "folder": "/",
        "rows": 900,
        "sheet_names": ["Overview", "RawData"],
        "cols": [
            {
                "long_name": "Time",
                "units": "ns",
                "comments": "",
                "type": 4,
                "values": [float(i) for i in range(900)],
            },
            {
                "long_name": "Y1",
                "units": "",
                "comments": "",
                "type": 1,
                "values": [float(i * 2) for i in range(900)],
            },
            {
                "long_name": "Y2",
                "units": "",
                "comments": "",
                "type": 1,
                "values": [float(i * 3) for i in range(900)],
            },
            {
                "long_name": "KeepMe",
                "units": "",
                "comments": "",
                "type": 1,
                "values": [100.0 + i for i in range(900)],
            },
        ],
    }
    runtime.graphs["Graph15"] = {
        "long_name": "Graph15",
        "folder": "/",
        "width_mm": 100.0,
        "height_mm": 70.0,
        "layers": {1: {"plots": [("Book24_A", "Book24_B")], "labels": {}}},
    }
    scripts_before = len(runtime.executed_scripts)
    book_obj_before = runtime.workbooks["Book24"]

    # 1. Write 821 rows across A:C by sheet_name; default tail_policy clears only A:C tail.
    xs = [i * 0.1 for i in range(821)]
    ys = [i * 0.5 for i in range(821)]
    zs = [i * 1.25 for i in range(821)]
    res = impl.origin_edit_worksheet(
        client,
        book_name="Book24",
        sheet_name="RawData",
        write_columns=[
            WriteColumnSpec(column="A", values=xs),
            WriteColumnSpec(column="B", values=ys),
            WriteColumnSpec(column="C", values=zs),
        ],
    )
    assert runtime.workbooks["Book24"] is book_obj_before
    assert runtime.graphs["Graph15"]["layers"][1]["plots"] == [("Book24_A", "Book24_B")]
    assert len(runtime.executed_scripts) == scripts_before  # zero newbook / LabTalk roundtrips!
    assert res.sheet_index == 2
    assert res.sheet_name == "RawData"
    assert res.rows_written == 821
    assert res.written_range == "A1:C821"
    assert [s.letter for s in res.endpoint_samples] == ["A", "B", "C"]
    assert res.endpoint_samples[0].first == pytest.approx(0.0)
    assert res.endpoint_samples[0].mid == pytest.approx(41.0)
    assert res.endpoint_samples[0].last == pytest.approx(82.0)
    assert res.endpoint_samples[2].last == pytest.approx(820 * 1.25)
    # Tail cleared ONLY in A:C; column D preserved intact through row 900.
    cols = runtime.workbooks["Book24"]["cols"]
    assert cols[0]["values"][821] is None and cols[1]["values"][899] is None
    assert cols[2]["values"][821] is None
    assert cols[3]["values"][821] == pytest.approx(921.0)
    assert cols[3]["values"][899] == pytest.approx(999.0)

    # 2. preserve_tail + offset start_row/start_col leaves rows before/after untouched.
    res_off = impl.origin_edit_worksheet(
        client,
        book_name="Book24",
        sheet_index=2,
        start_row=3,
        tail_policy="preserve_tail",
        write_columns=[
            WriteColumnSpec(column="B", values=[10.0, 20.0, 30.0]),
            WriteColumnSpec(column="C", values=[11.0, 21.0, 31.0]),
        ],
    )
    assert res_off.written_range == "B3:C5"
    assert cols[1]["values"][1] == pytest.approx(0.5)
    assert cols[1]["values"][2:5] == [10.0, 20.0, 30.0]
    assert cols[1]["values"][5] == pytest.approx(2.5)

    # 3. Validation errors: out-of-range index, disagreement, ragged lengths, non-finite float.
    with pytest.raises(OriginMCPError, match="out of range"):
        impl.origin_edit_worksheet(client, book_name="Book24", sheet_index=9, delete_rows=[])
    with pytest.raises(OriginMCPError, match="disagrees"):
        impl.origin_edit_worksheet(
            client,
            book_name="Book24",
            sheet_index=1,
            sheet_name="RawData",
            write_columns=[WriteColumnSpec(column="A", values=[1.0])],
        )
    with pytest.raises(OriginMCPError, match="Inconsistent column lengths"):
        impl.origin_edit_worksheet(
            client,
            book_name="Book24",
            write_columns=[
                WriteColumnSpec(column="A", values=[1.0, 2.0]),
                WriteColumnSpec(column="B", values=[3.0]),
            ],
        )
    with pytest.raises(OriginMCPError, match="Non-finite"):
        impl.origin_edit_worksheet(
            client,
            book_name="Book24",
            write_columns=[WriteColumnSpec(column="A", values=[float("inf")])],
        )

    # 4. Clear upgrade error against an older bridge lacking write_worksheet RPC.
    def _legacy_unknown(*args: Any, **kwargs: Any) -> Any:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "Unknown bridge RPC method: 'write_worksheet'.",
        )

    monkeypatch.setattr(OriginBridgeClient, "write_worksheet", _legacy_unknown)
    with pytest.raises(OriginMCPError, match="Upgrade the Windows Bridge"):
        impl.origin_edit_worksheet(
            client,
            book_name="Book24",
            write_columns=[WriteColumnSpec(column="A", values=[1.0])],
        )
