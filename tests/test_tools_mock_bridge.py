"""End-to-end offline tests of all 12 MCP tools over a strict TCP loopback Mock Origin Bridge."""

from __future__ import annotations

import asyncio
import json
import re
import struct
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import TextContent
from pydantic import ValidationError

from _png import _make_minimal_png
from origin_mcp import palettes as palettes_mod
from origin_mcp import paths as paths_mod
from origin_mcp.bridge.dispatcher import ThreadPumpDispatcher
from origin_mcp.bridge.server import OriginBridgeServer
from origin_mcp.bridge.wire import WireError
from origin_mcp.bridge_client import OriginBridgeClient
from origin_mcp.labtalk import FIELD_SEP, SENTINEL, mm_to_page_units
from origin_mcp.protocol import ErrorCode, OriginMCPError
from origin_mcp.server import TOOL_NAMES, create_server
from origin_mcp.tools import implementations as impl
from origin_mcp.tools.models import (
    ColormapSpec,
    ColumnMetadataSpec,
    CurveStyleSpec,
    DerivedColumnSpec,
    HeatmapBindingSpec,
    LabelSpec,
    LayerComposeSpec,
    LayerStyleSpec,
    PageResizeSpec,
    PlotBindingSpec,
    PolarAxisSpec,
    PolarReferenceCircleSpec,
    RowRangeSpec,
    StyleLayersResult,
    WriteColumnSpec,
)

_FS = FIELD_SEP
_LT_NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"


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
        self.abort_reference_circle: bool = False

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
        """Minimal stub recording RPC calls and returning a deterministic response."""
        call = {
            "book_name": book_name,
            "columns": columns,
            "sheet_index": sheet_index,
            "sheet_name": sheet_name,
            "start_row": start_row,
            "tail_policy": tail_policy,
        }
        self.write_worksheet_calls = getattr(self, "write_worksheet_calls", [])
        self.write_worksheet_calls.append(call)
        rows_written = len(columns[0]["values"])
        mid_off = (rows_written - 1) // 2
        resolved_idx = sheet_index if sheet_index is not None else 2
        return {
            "book_name": book_name,
            "sheet_index": resolved_idx,
            "sheet_name": sheet_name or "RawData",
            "rows": start_row + rows_written - 1,
            "cols": max(int(c["index"]) for c in columns),
            "rows_written": rows_written,
            "endpoint_samples": [
                {
                    "index": int(c["index"]),
                    "first": c["values"][0],
                    "mid": c["values"][mid_off],
                    "last": c["values"][-1],
                }
                for c in columns
            ],
            "columns": [],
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

        # 3a. Read-only worksheet metadata check (simulates page.active save/loop/restore)
        if f"{SENTINEL}{_FS}WKS_META" in script:
            book = self.workbooks[self.active_window]
            sheet_names = list(book.get("sheet_names") or [book.get("sheet_name") or "Sheet1"])
            orig_active = int(book.get("active_sheet_index", 1))
            if "int __orig_active = page.active;" in script:
                book["active_sheet_index"] = orig_active
            else:
                book["active_sheet_index"] = len(sheet_names)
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
                    r"plotxy\s+iy:=\[([A-Za-z0-9_]+)\]1!(?:\(([A-Z]+|\?),([A-Z]+)\)|([A-Z]+))\s+plot:=(\d+)",
                    line,
                )
                if pxy:
                    bk = pxy.group(1)
                    xc = pxy.group(2) if pxy.group(2) is not None else "?"
                    yc = pxy.group(3) if pxy.group(3) is not None else pxy.group(4)
                    actual_y = self.inject_stale_dataset or f"{bk}_{yc}"
                    actual_x = (
                        "" if xc == "?" else (getattr(self, "inject_stale_x", None) or f"{bk}_{xc}")
                    )
                    layers[curr_layer]["plots"].append((actual_x, actual_y))
                    layers[curr_layer]["plot_types"].append(int(pxy.group(5)))
                for attr, prop in (
                    ("x_from", r"layer\.x\.from"),
                    ("x_to", r"layer\.x\.to"),
                    ("x_inc", r"layer\.x\.inc"),
                    ("y_from", r"layer\.y\.from"),
                    ("y_to", r"layer\.y\.to"),
                    ("y_inc", r"layer\.y\.inc"),
                    ("x_reverse", r"layer\.x\.reverse"),
                ):
                    sm = re.search(rf"{prop}\s*=\s*({_LT_NUMBER});", line)
                    if sm:
                        layers[curr_layer][attr] = (
                            int(float(sm.group(1))) if attr == "x_reverse" else float(sm.group(1))
                        )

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
                    book_obj = self.workbooks.get(book_ref)
                    if not x_ds:
                        if book_obj is not None:
                            y_idx = ord(y_col.upper()) - ord("A")
                            ys = book_obj["cols"][y_idx]["values"]
                            npts = len(ys)
                            mid = (npts - 1) // 2
                            logs.append(
                                _FS.join(
                                    [
                                        SENTINEL,
                                        "BINDY",
                                        str(li),
                                        str(pi),
                                        f'[{book_ref}]Sheet1!{y_col}"Y data"',
                                        str(npts),
                                        str(ys[0]),
                                        str(ys[mid]),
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
                                        "BINDY",
                                        str(li),
                                        str(pi),
                                        y_ds,
                                        "3",
                                        "0.0",
                                        "1.0",
                                        "2.0",
                                        str(native_type),
                                    ]
                                )
                            )
                        continue
                    _, x_col = x_ds.rsplit("_", 1)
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
                if f"{SENTINEL}{_FS}REFCIRCLE{_FS}{li}{_FS}" in script:
                    assert (
                        "newbook sheet:=1 hidden:=1 result:=__refbk$;\n"
                        f'type "{SENTINEL}{_FS}REFBOOK{_FS}{li}{_FS}%(__refbk$)";'
                    ) in script
                    assert re.search(rf"layer -z {_LT_NUMBER}, [01];", script)
                    helper_name = f"Ref{gname}"
                    wb = self.workbooks[helper_name] = {
                        "long_name": "",
                        "folder": self.active_folder,
                        "rows": 0,
                        "cols": [],
                        "hidden": True,
                    }
                    logs.append(_FS.join([SENTINEL, "REFBOOK", str(li), helper_name]))
                    if self.abort_reference_circle:
                        return {
                            "ok": False,
                            "log": "\n".join(ln for ln in logs if f"{_FS}COMPOSED{_FS}" not in ln),
                            "active_window": gname,
                        }
                    rc_n = re.search(r"__refwks\.maxrows\s*=\s*(\d+);", script)
                    rc_r = re.search(rf"__refy\[__ri\]\s*=\s*({_LT_NUMBER});", script)
                    assert rc_n is not None and rc_r is not None
                    rc_pi = len(ldata["plots"]) + 1
                    n_rc = int(rc_n.group(1))
                    rad = float(rc_r.group(1))
                    wb["rows"] = n_rc
                    logs.append(
                        _FS.join(
                            [
                                SENTINEL,
                                "REFCIRCLE",
                                str(li),
                                str(rc_pi),
                                str(n_rc),
                                str(ldata["x_from"]),
                                str(ldata["x_to"]),
                                str(rad),
                                str(rad),
                                str(rad),
                                "200",
                            ]
                        )
                    )
                if f"{SENTINEL}{_FS}SCALE{_FS}{li}{_FS}" in script:
                    logs.append(
                        _FS.join(
                            [
                                SENTINEL,
                                "SCALE",
                                str(li),
                                str(ldata["x_from"]),
                                str(ldata["x_to"]),
                                str(ldata["x_inc"]),
                                str(ldata["y_from"]),
                                str(ldata["y_to"]),
                                str(ldata["y_inc"]),
                                str(ldata.get("x_reverse", 0)),
                                "1",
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

        if (
            f"{SENTINEL}{_FS}PLOT{_FS}" in script or f"{SENTINEL}{_FS}PLOTY{_FS}" in script
        ) and f"{SENTINEL}{_FS}PAGE" not in script:
            li_match = re.search(r"layer -s (\d+);", script)
            pi_match = re.search(r"range __dp = (\d+);", script)
            assert li_match and pi_match
            li, pi = int(li_match.group(1)), int(pi_match.group(1))
            layer = self.graphs[self.active_window]["layers"][li]
            x_ds, y_ds = layer["plots"][pi - 1]
            book_ref, y_col = y_ds.rsplit("_", 1)
            book = self.workbooks[book_ref]
            ys = book["cols"][ord(y_col) - ord("A")]["values"]
            mid = (len(ys) - 1) // 2
            typ = layer.get("plot_types", [200] * len(layer["plots"]))[pi - 1]
            if f"{SENTINEL}{_FS}PLOTY{_FS}" in script:
                logs.append(
                    _FS.join(
                        [
                            SENTINEL,
                            "PLOTY",
                            str(li),
                            str(pi),
                            y_ds,
                            str(len(ys)),
                            str(ys[0]),
                            str(ys[mid]),
                            str(ys[-1]),
                            str(typ),
                        ]
                    )
                )
            else:
                _, x_col = x_ds.rsplit("_", 1)
                xs = book["cols"][ord(x_col) - ord("A")]["values"]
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
            layers = self.graphs[self.active_window]["layers"]
            active_layer = 1
            fs_esc = re.escape(_FS)
            for line in script.splitlines():
                if selection := re.fullmatch(r"layer -s (\d+);", line):
                    active_layer = int(selection[1])
                if assignment := re.fullmatch(r"layer\.([xy])\.minorTicks = (\d+);", line):
                    layers[active_layer][f"{assignment[1]}_minor"] = int(assignment[2])
                if request := re.search(
                    rf"MINORTICKS{fs_esc}(\d+){fs_esc}\$\(page\.active\){fs_esc}"
                    r"\$\(layer\.([xy])\.minorTicks\)",
                    line,
                ):
                    count = layers[active_layer][f"{request[2]}_minor"]
                    logs.append(
                        _FS.join(
                            [SENTINEL, "MINORTICKS", request[1], str(active_layer), str(count)]
                        )
                    )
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
    style_script = runtime.executed_scripts[-1]
    assert "layer.unit = 4;" in style_script and "layer.fixed = 1;" in style_script
    assert "MINORTICKS" not in style_script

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
        for template, native in (
            ("ScAtTeR", 201),
            ("BAR", 215),
            ("BOX", 206),
            ("HIST", 219),
            ("PolarThetaRBar", 230),
        ):
            resp = _call_mcp_tool(
                mcp, "origin_compose_figure", {"layers": layers, "template": template + suffix}
            )
            assert resp["ok"], resp
            assert resp["data"]["verified_bindings"][0]["native_plot_type"] == native
        for template in ("violin", "pie", "polar", "polar_bar", "heatmap", "gl3d"):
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
    """Orchestration tests for bulk write forwarding, validation, active sheet, and upgrade err."""
    from pydantic import ValidationError

    client, runtime, *_ = mock_bridge_env
    runtime.workbooks["Book24"] = {
        "long_name": "MD Curve Data",
        "folder": "/",
        "rows": 900,
        "sheet_names": ["Overview", "RawData"],
        "active_sheet_index": 1,
        "cols": [
            {"long_name": "Time", "units": "ns", "comments": "", "type": 4, "values": [0.0]},
        ],
    }
    scripts_before = len(runtime.executed_scripts)

    # 1. Forwarding 821 rows across A:C by sheet_name produces zero LabTalk roundtrips.
    xs: list[float | int | str | None] = [i * 0.1 for i in range(821)]
    ys: list[float | int | str | None] = [i * 0.5 for i in range(821)]
    zs: list[float | int | str | None] = [i * 1.25 for i in range(821)]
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
    assert len(runtime.executed_scripts) == scripts_before
    forwarded = runtime.write_worksheet_calls[-1]
    assert forwarded["book_name"] == "Book24"
    assert forwarded["sheet_name"] == "RawData"
    assert forwarded["tail_policy"] == "clear_target_cols"
    assert [c["index"] for c in forwarded["columns"]] == [1, 2, 3]
    assert res.sheet_index == 2
    assert res.sheet_name == "RawData"
    assert res.rows_written == 821
    assert res.written_range == "A1:C821"
    assert [s.letter for s in res.endpoint_samples] == ["A", "B", "C"]
    assert res.endpoint_samples[0].mid == pytest.approx(41.0)
    assert res.endpoint_samples[2].last == pytest.approx(820 * 1.25)

    # 2. Offset start_row / preserve_tail formatting and forwarding.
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
    assert runtime.write_worksheet_calls[-1]["start_row"] == 3
    assert runtime.write_worksheet_calls[-1]["tail_policy"] == "preserve_tail"

    # 3. Pydantic rejects bool in column and values (M1); _normalize rejects ragged/inf.
    with pytest.raises(ValidationError):
        WriteColumnSpec.model_validate({"column": True, "values": [1.0]})
    with pytest.raises(ValidationError):
        WriteColumnSpec.model_validate({"column": "A", "values": [True]})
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

    # 4. Failed LabTalk sheet check restores page.active (M3).
    with pytest.raises(OriginMCPError, match="not found"):
        impl.origin_edit_worksheet(
            client,
            book_name="Book24",
            sheet_name="MissingSheet",
            delete_rows=[],
        )
    assert runtime.workbooks["Book24"]["active_sheet_index"] == 1
    assert "int __orig_active = page.active;" in runtime.executed_scripts[-1]
    assert "page.active = __orig_active;" in runtime.executed_scripts[-1]

    # 5. An unadvertised RPC rejection still requires a Bridge update.
    server = mock_bridge_env[3]
    dispatch = server._dispatch_request

    def reject_write(req: dict[str, Any], request_id: str) -> tuple[dict[str, Any], bool]:
        if req["method"] == "write_worksheet":
            raise WireError("INVALID_REQUEST", "Unknown bridge RPC method: 'write_worksheet'.")
        result, stop = dispatch(req, request_id)
        if req["method"] == "heartbeat":
            result["result"].pop("methods")
        return result, stop

    monkeypatch.setattr(server, "_dispatch_request", reject_write)
    with pytest.raises(OriginMCPError, match="Update is required") as incompatible:
        impl.origin_edit_worksheet(
            client,
            book_name="Book24",
            write_columns=[WriteColumnSpec(column="A", values=[1.0])],
        )
    assert incompatible.value.details["update_component"] == "bridge"
    assert incompatible.value.details["update_required"] is True
    assert "origin-mcp setup" in (incompatible.value.hint or "")


def test_inspect_graph_phase_a_readback_and_bounds_warnings() -> None:
    """Verify additive VM/CMAP/PLOTSTYLE/LABELMETA/LABELTEXT parsing and clipping warnings."""
    from origin_mcp.labtalk import FIELD_SEP, SENTINEL

    fs = FIELD_SEP
    p = f"{SENTINEL}{fs}"
    frame = f"{SENTINEL}FRAME_NONCE{fs}"
    label_text = "\n".join(
        [
            'X "q" $(x)\tA<|OMCP|>B',
            f"{p}LABELTEXT_BEGIN{fs}1{fs}Legend",
            f"{p}LABELTEXT_END{fs}1{fs}XB",
            f"{p}CMAP{fs}1{fs}FAKE.pal{fs}9{fs}9{fs}9{fs}9",
            "Tail  ",
        ]
    )
    # 50x33 mm page in 1/600 in: 1181 x 780. Layer 1: left=12, top=6, width=33, height=20 mm.
    main_log = "\n".join(
        [
            f"{p}PAGE{fs}GraphHM{fs}Heatmap{fs}/UNTITLED/{fs}1181{fs}780{fs}3{fs}1",
            f"{p}LAYER{fs}1{fs}12{fs}6{fs}33{fs}20{fs}1{fs}0{fs}10{fs}0{fs}5{fs}"
            f"2{fs}1{fs}1{fs}1{fs}10{fs}10{fs}4{fs}2{fs}4{fs}2{fs}1{fs}1{fs}9{fs}9",
            f"{p}PLOTREF{fs}1{fs}1{fs}105{fs}[??]!VM_226",
            f"{p}PLOTREF{fs}1{fs}2{fs}202{fs}[XY1]Sheet1!B",
            f"{p}CMAP{fs}1{fs}C:\\Origin\\Palettes\\Rainbow.pal{fs}-2{fs}4{fs}6{fs}1",
            # XB sits below layer (top=27..31 mm) but INSIDE 33 mm page -> NOT out_of_bounds.
            f"{p}LABEL{fs}1{fs}XB{fs}5{fs}-1{fs}10{fs}0{fs}2",
            f"{p}LABELMETA{fs}1{fs}XB{fs}472{fs}638{fs}236{fs}94{fs}1{fs}0",
            f"{frame}LABELTEXT_BEGIN{fs}1{fs}XB",
            label_text,
            f"{frame}LABELTEXT_END{fs}1{fs}XB",
            # YL clips past left edge of page (left=-8.5 mm) -> outside_page.
            f"{p}LABEL{fs}1{fs}YL{fs}-2{fs}2.5{fs}10{fs}90{fs}2",
            f"{p}LABELMETA{fs}1{fs}YL{fs}-200{fs}200{fs}100{fs}300{fs}1{fs}0",
            # Legend stays inside page (left=40..48 mm) but extends past layer right (45 mm).
            f"{p}LABEL{fs}1{fs}Legend{fs}9{fs}4{fs}8{fs}0{fs}0",
            f"{p}LABELMETA{fs}1{fs}Legend{fs}945{fs}200{fs}189{fs}200{fs}1{fs}1",
            f"{frame}LABELTEXT_BEGIN{fs}1{fs}Legend",
            r"\l(1) Line 1",
            r"\l(2) Line 2",
            f"{frame}LABELTEXT_END{fs}1{fs}Legend",
            # Legacy 8-field label with no LABELMETA/LABELTEXT stays backward-compatible.
            f"{p}LABEL{fs}1{fs}hdrA{fs}1{fs}4.5{fs}9{fs}0{fs}2",
            f"{p}INSPECT_END",
        ]
    )
    vm_log = "\n".join(
        [
            f"{p}MATRIXVM{fs}2{fs}2{fs}-2{fs}1{fs}4",
            f'{p}VMSRC{fs}[HMProbe]GridSheet!A"Y"{fs}[HMProbe]GridSheet!B"1"{fs}'
            f'[HMProbe]GridSheet!B"1"',
        ]
    )
    xy_log = "\n".join(
        [
            f"{p}PLOT{fs}1{fs}2{fs}[XY1]Sheet1!A{fs}[XY1]Sheet1!B{fs}3{fs}"
            f"0{fs}1{fs}1{fs}2{fs}2{fs}3{fs}202",
            f"{p}PLOTSTYLE{fs}1{fs}2{fs}28075553{fs}750{fs}0{fs}2{fs}5",
        ]
    )

    nonces: list[str] = []

    class _StubClient:
        def for_target(self, target: str | None = None) -> _StubClient:
            return self

        def run_labtalk(
            self,
            script: str,
            *,
            capture_log: bool = True,
            read_only: bool = False,
            timeout: float | None = None,
        ) -> dict[str, Any]:
            if "MATRIXVM" in script:
                return {"ok": True, "log": vm_log, "active_window": "GraphHM"}
            if "PLOTSTYLE" in script:
                return {"ok": True, "log": xy_log, "active_window": "GraphHM"}
            nonce = re.search(rf"{SENTINEL}([a-f0-9]{{32}}){re.escape(fs)}LABELTEXT_BEGIN", script)
            assert nonce is not None
            nonces.append(nonce[1])
            return {
                "ok": True,
                "log": main_log.replace("FRAME_NONCE", nonce[1]).replace("\n", "\r\n"),
                "active_window": "GraphHM",
            }

    insp = impl.origin_inspect_graph(_StubClient(), graph_name="GraphHM")  # type: ignore[arg-type]
    again = impl.origin_inspect_graph(_StubClient(), graph_name="GraphHM")  # type: ignore[arg-type]
    assert insp == again
    assert len(set(nonces)) == 2
    assert insp.complete is True

    cmap = insp.layers[0].colormap
    assert cmap is not None
    assert cmap.palette_name == r"C:\Origin\Palettes\Rainbow.pal"
    assert cmap.palette_exists is None
    assert (cmap.zmin, cmap.zmax, cmap.num_major_levels, cmap.num_minor_levels) == (-2, 4, 6, 1)

    ds_vm, ds_xy = insp.datasets
    assert ds_vm.source_range == "[??]!VM_226"
    assert ds_vm.book_short_name == "HMProbe"
    assert ds_vm.vm_source is not None
    assert ds_vm.vm_source.resolved is True
    assert (ds_vm.vm_source.book_short_name, ds_vm.vm_source.sheet_name) == (
        "HMProbe",
        "GridSheet",
    )

    assert ds_xy.style is not None
    assert ds_xy.style.color_raw == 28075553
    assert ds_xy.style.color_hex == "#2166AC"
    assert ds_xy.style.line_width_pt == pytest.approx(1.5)
    assert (ds_xy.style.line_style, ds_xy.style.symbol_shape) == (0, 2)
    assert ds_xy.style.symbol_size_raw == 5

    by_name = {lbl.name: lbl for lbl in insp.labels}
    assert by_name["XB"].text == label_text
    assert by_name["XB"].frame_visible is False
    assert by_name["XB"].out_of_bounds is False
    assert by_name["XB"].bbox is not None and by_name["XB"].bbox.unit == "mm"

    assert by_name["YL"].out_of_bounds is True
    assert by_name["YL"].bounds_reason == "outside_page"

    assert by_name["Legend"].text == "\\l(1) Line 1\n\\l(2) Line 2"
    assert by_name["Legend"].frame_visible is True
    assert by_name["Legend"].out_of_bounds is True
    assert by_name["Legend"].bounds_reason == "outside_layer_frame"

    assert by_name["hdrA"].text is None
    assert by_name["hdrA"].bbox is None
    assert by_name["hdrA"].out_of_bounds is False
    assert len(insp.warnings) == 2

    # L6: VM backing range without sheet name stays unresolved.
    assert impl._split_range_book_sheet("[Book]!A") == ("Book", None)


def test_structured_histogram_box_bar_column_and_univariate_guards(
    mock_bridge_env: Any,
) -> None:
    """Verify bar/column styling switches, histogram/box indexed readback, and univariate guards."""
    client, runtime, *_ = mock_bridge_env
    # 1. Horizontal bar (215) and column (203) with verified -pfb / -pbc / -vg / -w switches.
    bar_res = impl.origin_compose_figure(
        client,
        layers=[
            LayerComposeSpec(
                layer_index=1,
                left_mm=15,
                top_mm=10,
                width_mm=60,
                height_mm=40,
                plots=[
                    PlotBindingSpec(
                        book_short_name="FeDOS1",
                        x_col="A",
                        y_col="B",
                        plot_kind="bar",
                        fill_color_hex="#4C8EDA",
                        border_color_hex="#1F3A5F",
                        width_pt=1.0,
                        bar_gap_pct=25.0,
                        expected_x_first=-5.0,
                        expected_y_mid=3.2,
                    )
                ],
            )
        ],
    )
    bar_script = runtime.executed_scripts[-1]
    assert "win -t p bar;" in bar_script
    assert "plotxy iy:=[FeDOS1]1!(A,B) plot:=215" in bar_script
    assert "set %C -pfb color(76,142,218);" in bar_script
    assert "set %C -pbc color(31,58,95);" in bar_script
    assert "set %C -vg 25;" in bar_script
    assert "set %C -w 500;" in bar_script
    assert bar_res.verified_bindings[0].native_plot_type == 215
    assert bar_res.verified_bindings[0].requested_plot_kind == "bar"

    col_res = impl.origin_compose_figure(
        client,
        layers=[
            LayerComposeSpec(
                layer_index=1,
                left_mm=15,
                top_mm=10,
                width_mm=60,
                height_mm=40,
                plots=[
                    PlotBindingSpec(
                        book_short_name="FeDOS1",
                        x_col="A",
                        y_col="C",
                        plot_kind="column",
                    )
                ],
            )
        ],
    )
    assert col_res.verified_bindings[0].native_plot_type == 203
    impl.origin_style_layers(
        client,
        graph_name=col_res.short_name,
        layers=[
            LayerStyleSpec(
                layer_index=1,
                curves=[
                    CurveStyleSpec(
                        plot_index=1,
                        fill_color_hex="#E06C75",
                        border_color_hex="#282C34",
                        bar_gap_pct=15.0,
                    )
                ],
            )
        ],
    )
    style_script = runtime.executed_scripts[-1]
    assert "set %C -pfb color(224,108,117);" in style_script
    assert "set %C -pbc color(40,44,52);" in style_script
    assert "set %C -vg 15;" in style_script

    # 2. Univariate histogram (219) and box (206) compose + inspect.
    for kind, expected_id in (("histogram", 219), ("box", 206)):
        uni_res = impl.origin_compose_figure(
            client,
            layers=[
                LayerComposeSpec(
                    layer_index=1,
                    left_mm=15,
                    top_mm=10,
                    width_mm=60,
                    height_mm=40,
                    plots=[
                        PlotBindingSpec(
                            book_short_name="FeDOS1",
                            y_col="B",
                            plot_kind=kind,  # type: ignore[arg-type]
                            expected_y_mid=3.2,
                        )
                    ],
                )
            ],
        )
        uni_script = runtime.executed_scripts[-1]
        assert f"plotxy iy:=[FeDOS1]1!B plot:={expected_id}" in uni_script
        assert "BINDY" in uni_script
        assert uni_res.verified_bindings[0].native_plot_type == expected_id
        assert uni_res.verified_bindings[0].data_kind == "y"
        assert uni_res.verified_bindings[0].requested_plot_kind == kind
        inspected = impl.origin_inspect_graph(client, graph_name=uni_res.short_name)
        assert inspected.complete
        assert inspected.datasets[0].native_plot_type == expected_id
        assert inspected.datasets[0].data_kind == "y"
        assert inspected.datasets[0].y_col == "B"

    # 3. Univariate expected_x_* rejection (both explicit plot_kind and template-inferred).
    with pytest.raises(ValidationError, match="expected_x"):
        PlotBindingSpec(
            book_short_name="FeDOS1",
            y_col="B",
            plot_kind="histogram",
            expected_x_first=0.0,
        )
    with pytest.raises(OriginMCPError) as exc:
        impl.origin_compose_figure(
            client,
            template="box",
            layers=[
                LayerComposeSpec(
                    layer_index=1,
                    left_mm=10,
                    top_mm=10,
                    width_mm=40,
                    height_mm=40,
                    plots=[
                        PlotBindingSpec(
                            book_short_name="FeDOS1",
                            y_col="B",
                            expected_x_last=5.0,
                        )
                    ],
                )
            ],
        )
    assert exc.value.code == ErrorCode.INVALID_REQUEST


def test_polar_bar_24_sector_rose_reference_circle_and_independent_ticks(
    mock_bridge_env: Any,
) -> None:
    """Verify 24-sector pre-binned polar_bar, explicit zero/direction, ref circle, & polar ticks."""
    client, runtime, *_ = mock_bridge_env
    angles = [7.5 + 15.0 * i for i in range(24)]
    radii = [0.5 + 0.1 * (i % 8) for i in range(24)]
    runtime.workbooks["Rose24"] = {
        "long_name": "24-Sector Rose",
        "folder": "/",
        "rows": 24,
        "cols": [
            {"long_name": "Angle", "units": "deg", "comments": "", "type": 4, "values": angles},
            {"long_name": "Value", "units": "a.u.", "comments": "", "type": 1, "values": radii},
        ],
    }

    res = impl.origin_compose_figure(
        client,
        layers=[
            LayerComposeSpec(
                layer_index=1,
                left_mm=20,
                top_mm=15,
                width_mm=70,
                height_mm=70,
                plots=[
                    PlotBindingSpec(
                        book_short_name="Rose24",
                        x_col="A",
                        y_col="B",
                        plot_kind="polar_bar",
                        fill_color_hex="#4C8EDA",
                        border_color_hex="#1F3A5F",
                        bar_gap_pct=0.0,
                        expected_x_first=7.5,
                        expected_x_last=352.5,
                    )
                ],
                polar=PolarAxisSpec(
                    angular_from=0.0,
                    angular_to=360.0,
                    angular_inc=30.0,
                    angular_zero_deg=0,
                    angular_direction="counterclockwise",  # type: ignore[arg-type]
                    radial_from=0.0,
                    radial_to=2.0,
                    radial_inc=0.5,
                    reference_circle=PolarReferenceCircleSpec(
                        radius=1.0,
                        color_hex="#333333",
                        width_pt=0.8,
                        line_style="dash",
                        n_points=361,
                    ),
                ),
            )
        ],
    )
    script = runtime.executed_scripts[-1]
    assert "win -t p PolarThetaRBar;" in script
    assert "plotxy iy:=[Rose24]1!(A,B) plot:=230" in script
    assert "layer -z 0, 0;" in script
    assert "layer -b pr" not in script
    assert "newbook sheet:=1 hidden:=1 result:=__refbk$;" in script
    assert "__refwks.maxrows = 361;" in script
    # Both axes must be configured after the reference-circle plotxy.
    ref_plot_pos = script.index("plotxy iy:=[%(__refbk$)]1!(A,B) plot:=200")
    assert script.index("layer.x.inc = 30;") > ref_plot_pos
    assert script.index("layer.y.to = 2;") > ref_plot_pos

    assert res.verified_bindings[0].native_plot_type == 230
    assert res.verified_bindings[0].n_points == 24
    assert len(res.layer_scales) == 1
    assert res.layer_scales[0].is_polar is True
    assert res.layer_scales[0].y_to == pytest.approx(2.0)
    assert len(res.reference_circles) == 1
    rc = res.reference_circles[0]
    assert runtime.workbooks[rc.helper_book_short_name]["hidden"] is True
    assert rc.n_points == 361
    assert rc.native_plot_type == 200
    assert rc.angular_first == pytest.approx(0.0)
    assert rc.angular_last == pytest.approx(360.0)
    assert rc.radius_mid == pytest.approx(1.0)
    assert any("layer -z" in w for w in res.warnings)

    # Independent radial vs angular tick styling in origin_style_layers(polar=True):
    # unset shared/default fields must NOT be emitted on polar layers.
    impl.origin_style_layers(
        client,
        graph_name=res.short_name,
        layers=[
            LayerStyleSpec(
                layer_index=1,
                polar=True,
                y_thickness_pt=0.8,
                y_major_ticks="in",
                y_minor_tick_dir="none",
                y_tick_length_pt=2.5,
                y_minor_ticks=0,
                y_tick_label_pt=8.0,
                y_show_labels=True,
            )
        ],
    )
    radial_only = runtime.executed_scripts[-1]
    assert "layer.unit =" not in radial_only and "layer.fixed =" not in radial_only
    assert "layer.y.thickness = 0.8;" in radial_only
    assert "layer.y.ticks = 1;" in radial_only
    assert "layer.y.tickLength = 2.5;" in radial_only
    assert "layer.y.minorTicks = 0;" in radial_only
    assert "layer.y.label.pt = 8;" in radial_only
    assert "layer.y.showLabels = 1;" in radial_only
    # Angular axis and cartesian x2/y2 spines must NOT be touched!
    assert "layer.x.thickness" not in radial_only
    assert "layer.x.ticks" not in radial_only
    assert "layer.x.tickLength" not in radial_only
    assert "layer.x.mtickLength" not in radial_only
    assert "layer.x.minorTicks" not in radial_only
    assert "layer.x.showLabels" not in radial_only
    assert "layer.x.label.pt" not in radial_only
    assert "layer.x2." not in radial_only
    assert "layer.y2." not in radial_only

    # Separate non-equal angular vs radial styling in one call.
    impl.origin_style_layers(
        client,
        graph_name=res.short_name,
        layers=[
            LayerStyleSpec(
                layer_index=1,
                polar=True,
                x_tick_length_pt=4.0,
                y_tick_length_pt=2.0,
                x_tick_label_pt=9.0,
                y_tick_label_pt=7.0,
            )
        ],
    )
    both_axes = runtime.executed_scripts[-1]
    assert "layer.x.tickLength = 4;" in both_axes
    assert "layer.y.tickLength = 2;" in both_axes
    assert "layer.x.label.pt = 9;" in both_axes
    assert "layer.y.label.pt = 7;" in both_axes
    assert "layer.x.ticks" not in both_axes
    assert "layer.y.ticks" not in both_axes

    for spec_fields, expected in (
        ({"y_major_ticks": "in"}, "layer.y.ticks = (layer.y.ticks & 12) + 1;"),
        ({"y_minor_tick_dir": "both"}, "layer.y.ticks = (layer.y.ticks & 3) + 12;"),
        ({"x_major_ticks": "out"}, "layer.x.ticks = (layer.x.ticks & 12) + 2;"),
        (
            {"x_major_ticks": None, "x_minor_tick_dir": "none"},
            "layer.x.ticks = (layer.x.ticks & 3) + 0;",
        ),
        ({"y_major_ticks": None}, None),
    ):
        spec = LayerStyleSpec.model_validate({"layer_index": 1, "polar": True, **spec_fields})
        impl.origin_style_layers(client, graph_name=res.short_name, layers=[spec])
        script = runtime.executed_scripts[-1]
        commands = [line for line in script.splitlines() if ".ticks = " in line]
        assert commands == ([expected] if expected else [])
        assert "layer.unit =" not in script and "layer.fixed =" not in script
        assert "MINORTICKS" not in script

    layer = runtime.graphs[res.short_name]["layers"][1]
    radial_range = {"layer_index": 1, "polar": True, "y_from": 0, "y_to": 2.5, "y_inc": 1}
    for fields, live_count, expected_count, lands in (
        ({}, 2, 2, False),
        ({"y_minor_ticks": None}, 2, 2, False),
        ({"y_minor_ticks": 1}, 2, 1, True),
        ({"y_minor_ticks": 0}, 2, 0, False),
        ({}, "--", None, False),
    ):
        layer["y_minor"] = live_count
        styled = impl.origin_style_layers(
            client,
            graph_name=res.short_name,
            layers=[LayerStyleSpec.model_validate({**radial_range, **fields})],
            check_corner_minor_ticks=True,
        )
        if expected_count is None:
            assert styled.corner_tick_checks == []
            assert "Y-axis: Skipped corner check" in styled.warnings[0]
        else:
            [check] = styled.corner_tick_checks
            assert (check.minor_ticks, check.lands_on_minor_tick) == (expected_count, lands)
            assert bool(styled.warnings) is not lands
        script = runtime.executed_scripts[-1]
        if fields.get("y_minor_ticks") is None:
            assert "$(layer.y.minorTicks)" in script and "layer.y.minorTicks =" not in script
        else:
            assert "MINORTICKS" not in script
            assert layer["y_minor"] == expected_count
    with pytest.raises(ValidationError, match=r"PolarAxisSpec\.angular_direction"):
        LayerStyleSpec(layer_index=1, polar=True, x_reverse=False)
    assert LayerStyleSpec(layer_index=1, x_reverse=False).x_reverse is False


def test_reference_circle_failure_and_retry_report_distinct_hidden_helpers(
    mock_bridge_env: Any,
) -> None:
    client, runtime, *_ = mock_bridge_env
    runtime.abort_reference_circle = True
    radius = 1234567.5
    layer = LayerComposeSpec(
        layer_index=1,
        left_mm=15,
        top_mm=15,
        width_mm=60,
        height_mm=60,
        polar=PolarAxisSpec(reference_circle=PolarReferenceCircleSpec(radius=radius)),
    )

    with pytest.raises(OriginMCPError) as exc:
        impl.origin_compose_figure(client, layers=[layer])

    assert exc.value.code == ErrorCode.LABTALK_RUNTIME_ERROR
    [book] = exc.value.details["reference_circle_workbooks"]
    assert exc.value.details["graph_name"] in runtime.graphs
    assert runtime.workbooks[book]["hidden"] is True
    assert runtime.workbooks[book]["rows"] == 0

    runtime.abort_reference_circle = False
    retry = impl.origin_compose_figure(client, layers=[layer])
    [circle] = retry.reference_circles
    assert circle.helper_book_short_name != book
    assert runtime.workbooks[circle.helper_book_short_name]["hidden"] is True
    assert circle.radius_mid == radius


def test_new_plot_and_style_numbers_reject_nonfinite_values() -> None:
    for model, base, fields in (
        (PolarReferenceCircleSpec, {"radius": 1}, ("radius", "width_pt")),
        (
            PolarAxisSpec,
            {},
            (
                "angular_from",
                "angular_to",
                "angular_inc",
                "angular_zero_deg",
                "radial_from",
                "radial_to",
                "radial_inc",
            ),
        ),
        (
            PlotBindingSpec,
            {"book_short_name": "Book1", "y_col": "B"},
            (
                "width_pt",
                "bar_gap_pct",
                "symbol_size_pt",
            ),
        ),
        (CurveStyleSpec, {"plot_index": 1}, ("width_pt", "bar_gap_pct", "symbol_size_pt")),
        (
            LayerStyleSpec,
            {"layer_index": 1, "polar": True},
            (
                "x_thickness_pt",
                "y_thickness_pt",
                "x_tick_length_pt",
                "y_tick_length_pt",
                "x_minor_tick_length_pt",
                "y_minor_tick_length_pt",
                "x_tick_label_pt",
                "y_tick_label_pt",
            ),
        ),
    ):
        for field in fields:
            for value in (float("nan"), float("inf"), float("-inf")):
                with pytest.raises(ValidationError, match="finite_number"):
                    model.model_validate({**base, field: value})


def test_polar_bar_incomplete_readback_and_layout_guards(
    mock_bridge_env: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Incomplete sector/scale/ref-circle readback and multi-layer/mixed polar must fail loudly."""
    client, runtime, *_ = mock_bridge_env
    polar_layer = LayerComposeSpec(
        layer_index=1,
        left_mm=15,
        top_mm=15,
        width_mm=60,
        height_mm=60,
        plots=[
            PlotBindingSpec(book_short_name="FeDOS1", x_col="A", y_col="B", plot_kind="polar_bar")
        ],
        polar=PolarAxisSpec(
            radial_from=0.0,
            radial_to=4.0,
            reference_circle=PolarReferenceCircleSpec(radius=1.5, n_points=181),
        ),
    )

    # 1. Multi-layer polar and mixed polar+cartesian rejected with origin_merge_graphs hint.
    with pytest.raises(OriginMCPError) as exc_mix:
        impl.origin_compose_figure(
            client,
            layers=[
                LayerComposeSpec(
                    layer_index=1,
                    left_mm=10,
                    top_mm=10,
                    width_mm=50,
                    height_mm=50,
                    plots=[
                        PlotBindingSpec(book_short_name="FeDOS1", y_col="B", plot_kind="polar_bar"),
                        PlotBindingSpec(book_short_name="FeDOS1", y_col="C", plot_kind="line"),
                    ],
                )
            ],
        )
    assert exc_mix.value.code == ErrorCode.INVALID_REQUEST
    assert exc_mix.value.hint and "origin_merge_graphs" in exc_mix.value.hint

    with pytest.raises(OriginMCPError) as exc_multi:
        impl.origin_compose_figure(
            client,
            layers=[
                polar_layer,
                LayerComposeSpec(
                    layer_index=2,
                    left_mm=90,
                    top_mm=15,
                    width_mm=60,
                    height_mm=60,
                    plots=[
                        PlotBindingSpec(
                            book_short_name="FeDOS1", x_col="A", y_col="C", plot_kind="polar_bar"
                        )
                    ],
                ),
            ],
        )
    assert exc_multi.value.code == ErrorCode.INVALID_REQUEST
    assert exc_multi.value.hint and "origin_merge_graphs" in exc_multi.value.hint

    original_run = runtime.run_labtalk

    def rewrite_record(
        kind: str, fields: slice | None, replacement: list[str]
    ) -> Callable[..., dict[str, Any]]:
        def run(script: str, **kwargs: Any) -> dict[str, Any]:
            out = dict(original_run(script, **kwargs))
            lines = []
            for line in out["log"].splitlines():
                parts = line.split(_FS)
                if parts[:2] != [SENTINEL, kind]:
                    lines.append(line)
                elif fields is not None:
                    parts[fields] = replacement
                    lines.append(_FS.join(parts))
            out["log"] = "\n".join(lines)
            return out

        return run

    for kind, fields, replacement, expected in (
        ("SCALE", None, [], {"reason": "incomplete_scale_readback"}),
        ("REFCIRCLE", None, [], {"reason": "incomplete_reference_circle_readback"}),
        ("BIND", slice(6, None), [], {"reason": "incomplete_readback"}),
        (
            "REFCIRCLE",
            slice(10, 11),
            ["201"],
            {"reason": "reference_circle_mismatch", "actual_native_plot_type": 201},
        ),
    ):
        with monkeypatch.context() as ctx:
            ctx.setattr(runtime, "run_labtalk", rewrite_record(kind, fields, replacement))
            with pytest.raises(OriginMCPError) as exc:
                impl.origin_compose_figure(client, layers=[polar_layer])
        assert exc.value.code == ErrorCode.DATA_BINDING_MISMATCH
        assert any(
            expected.items() <= mismatch.items() for mismatch in exc.value.details["mismatches"]
        )

    with monkeypatch.context() as ctx:
        ctx.setattr(runtime, "run_labtalk", rewrite_record("SCALE", slice(7, 8), ["5.0"]))
        warned = impl.origin_compose_figure(client, layers=[polar_layer])
        assert any("radial_to" in w for w in warned.warnings)

    # The template can resolve to native plot type 203.
    monkeypatch.setattr(runtime, "inject_plot_type", 203, raising=False)
    resolved = impl.origin_compose_figure(client, layers=[polar_layer])
    assert resolved.verified_bindings[0].native_plot_type == 203


def test_heatmap_compose_verifies_whole_sheet_binding(
    mock_bridge_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, runtime, *_ = mock_bridge_env
    expected_book = "FeDOS1"
    vm_source = expected_book
    fail_creation = False
    scripts: list[str] = []

    def run(script: str, **kwargs: Any) -> dict[str, Any]:
        del kwargs
        scripts.append(script)
        records: list[tuple[Any, ...]]
        if "vmatrix __hm = VM4;" in script:
            records = [("HEATMAP_SAMPLES", 1, 3, 2, -4, 0, 5)]
        elif fail_creation:
            records = [("HEATMAP_SOURCE_BEGIN", 1), ("HEATMAP_SOURCE", 1, "Grid", 3, 2)]
        else:
            assert "plotvm irng:=[FeDOS1]2! rowpos:=0 colpos:=0 format:=1 type:=105" in script
            assert script.index("HEATMAP_SOURCE") < script.index("win -t p")
            records = [
                ("HEATMAP_SOURCE", 1, "Grid", 3, 2),
                ("CREATED", "GraphHM"),
                ("HEATMAP_BIND", 1, 105, "[??]!VM4", f"[{vm_source}]Grid!A"),
                ("COMPOSED", "GraphHM", "", "/UNTITLED/", 1181, 780, 3, 1),
            ]
        return {
            "ok": not fail_creation,
            "log": _phase_b_records(records),
            "active_window": "GraphHM",
        }

    monkeypatch.setattr(runtime, "run_labtalk", run)
    layers = [
        LayerComposeSpec(
            layer_index=1,
            left_mm=8,
            top_mm=5,
            width_mm=30,
            height_mm=20,
            heatmap=HeatmapBindingSpec(book_short_name=expected_book, sheet_index=2),
        )
    ]
    composed = impl.origin_compose_figure(client, layers=layers)
    assert len(scripts) == 2
    binding = composed.verified_bindings[0]
    assert binding.native_plot_type == 105
    assert binding.n_points == 6
    assert [s.value for s in binding.matrix_samples] == [-4, 0, 5]
    assert binding.vm_source is not None and binding.vm_source.sheet_index == 2
    vm_source = "OtherBook"
    with pytest.raises(OriginMCPError) as mismatch:
        impl.origin_compose_figure(client, layers=layers)
    assert mismatch.value.code == ErrorCode.DATA_BINDING_MISMATCH
    assert mismatch.value.details["graph_name"] == "GraphHM"
    assert mismatch.value.details["mismatches"][0]["reason"] == "heatmap_binding_readback"

    fail_creation = True
    with pytest.raises(OriginMCPError) as creation:
        impl.origin_compose_figure(client, layers=layers)
    assert creation.value.code == ErrorCode.LABTALK_RUNTIME_ERROR
    assert creation.value.details["stage"] == "graph_creation"


def _phase_b_records(rows: list[tuple[Any, ...]]) -> str:
    return "\n".join(_FS.join(map(str, (SENTINEL, *row))) for row in rows)


def test_heatmap_palette_preflight_and_verified_canvas_resize(
    mock_bridge_env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, runtime, *_ = mock_bridge_env
    checked: list[str] = []
    scripts: list[str] = []
    mutation = "success"
    project = "a"
    markers: dict[str, str] = {}
    uids = {(0, 0): 101, (1, 0): 201, (1, 2): 301}
    writes: list[str] = []
    active_layer = 2
    original_cartesian_settings = (1, 0, 2, 1)
    settings = original_cartesian_settings
    dims = (1000, 1000)
    journal: tuple[int, tuple[int, int, int, int], tuple[int, int]] | None = None

    def to_local(path: str) -> Path:
        nonlocal project
        checked.append(path)
        if mutation == "project_switched":
            project = "b"
        if mutation in ("graph_replaced", "layer_reordered", "plot_replaced"):
            key = {"graph_replaced": (0, 0), "layer_reordered": (1, 0), "plot_replaced": (1, 2)}
            uids[key[mutation]] += 1
        return tmp_path.joinpath(*PureWindowsPath(path).parts[1:])

    monkeypatch.setattr(palettes_mod, "to_local_path", to_local)

    def run(script: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal active_layer, settings, dims, journal
        scripts.append(script)
        records: list[tuple[Any, ...]] = []
        marker = "_omcpPaletteToken"
        interrupted = False
        if "PALETTE_DIRS" in script:
            assert kwargs["read_only"]
            assert "layer.cmap.load" not in script
            assert script.index("layer -s 1;") < script.index("layer -s $(__cm_layer);")
            active_layer = 2 if "layer -s $(__cm_layer);" in script else 1
            match_token = re.search(r"_omcpPaletteToken\[1\] = (\d+);", script)
            assert match_token
            markers[project] = match_token[1]
            if mutation in ("preflight_lost", "all_unreachable"):
                raise OriginMCPError(ErrorCode.BRIDGE_UNREACHABLE, "preflight reply lost")
            records = [("PALETTE_UID", *key, uid) for key, uid in uids.items()]
            if mutation != "directories_unreported":
                records.append(("PALETTE_DIRS", r"C:\UFF", r"C:\Program"))
            if "PALETTE_LAYERS" in script:
                records.append(("PALETTE_LAYERS", 1))
        elif "PALETTE_CLEAN" in script:
            if mutation == "all_unreachable":
                raise OriginMCPError(ErrorCode.BRIDGE_UNREACHABLE, "cleanup unreachable")
            if (token_value := markers.get(project)) and f"[1] == {token_value}" in script:
                del markers[project]
            records = [("PALETTE_CLEAN",)]
        elif mutation == "wrong_plot":
            records = [("CMAP_TARGET_ERROR", 1, 2, 202, 1)]
        elif "RESIZE_RECOVERED" in script:
            assert journal is not None
            token, saved_settings, old_dims = journal
            assert f"[1] == {token}" in script and "uid2name(101)" in script
            assert script.index("range2uid(__rs_graph$)") < script.index("page.kar = __rs_kar")
            assert script.index("range2uid(__rs_layer_ref$)") < script.index("layer.fixed =")
            if mutation == "unreachable":
                raise OriginMCPError(ErrorCode.BRIDGE_UNREACHABLE, "simulated outage")
            settings = saved_settings
            records = [("RESIZE_RECOVERED", *old_dims, *dims)]
            journal = None
        else:
            if mutation == "apply_not_dispatched":
                raise OriginMCPError(ErrorCode.BRIDGE_UNREACHABLE, "apply not dispatched")
            assert script.index("PALETTE_PROJECT_CHANGED") < script.index("win -a")
            assert script.index(f"del {marker};") < script.index("layer.cmap.load")
            token_value = markers.pop(project, "")
            if not token_value or f"[1] == {token_value}" not in script:
                records = [("PALETTE_PROJECT_CHANGED",)]
            else:
                for key, uid in uids.items():
                    if f"if (!(__pb_uid == {uid}))" not in script:
                        assert script.index("PALETTE_OBJECT_CHANGED") < script.index(
                            "layer.cmap.load"
                        )
                        records = [("PALETTE_CONSUMED",), ("PALETTE_OBJECT_CHANGED", *key)]
                        return {"ok": True, "log": _phase_b_records(records)}
                writes.append(project)
                assert "layer.x.ticks =" not in script
                snap = re.search(r"%\(__rs_journal\$\)\[1\] = ([0-9]+);", script)
                assert snap
                assert snap.end() < script.index("layer.fixed = 1;") < script.index("page.width =")
                assert script.index("page.kar = 0;") < script.index("page.height =")
                assert "RESIZE_PREVIOUS_RECOVERED" in script and "doc -uw" not in script
                assert script.rindex("page.unit = __rs_page_unit;") < script.index(
                    "RESIZE_LAYER_AFTER"
                )
                assert script.rindex("layer.unit = __rs_unit;") < script.index("RESIZE_LAYER_AFTER")
                match = re.search(r'layer\.cmap\.load\("([^"]+)"\)', script)
                assert match and to_local(match[1]).is_file()
                assert script.index("layer.cmap.SetLevels(1);") < match.start()
                pal = "wrong.pal" if mutation == "bad_palette_readback" else match[1]
                if journal is not None:
                    _, settings, _ = journal  # Pending native journal restored before a retry.
                journal = (int(snap[1]), settings, dims)
                records = [
                    ("PALETTE_CONSUMED",),
                    ("CMAP_APPLIED", 1, 2, pal, -3, 3, 9, 1),
                    ("STYLE_LAYER_DONE", 1),
                    ("RESIZE_BEGIN", *dims, 101),
                    ("RESIZE_LAYER_BEFORE", 1, 4, 0, 11, 4, 26, 22, 9, 10),
                    ("RESIZE_LABEL_BEFORE", 1, "XB", 0, -1, 100, 600, 200, 100, 10),
                    ("RESIZE_WIDTH", 1181),
                ]
                settings = (4, 1, 3, 0)
                dims = (1181, dims[1])
                interrupted = mutation in ("aborted", "unreachable")
                if not interrupted:
                    _, settings, old_dims = journal
                    journal = None
                    dims = (1181, 999 if mutation == "bad_resize_readback" else 780)
                    records.extend(
                        [
                            ("RESIZE_RESTORED", *old_dims, *dims),
                            ("RESIZE_PAGE", *dims, 3, 1),
                            (
                                "RESIZE_LAYER_AFTER",
                                1,
                                4,
                                0,
                                11,
                                4,
                                26,
                                22,
                                12 if mutation == "bad_final_font_readback" else 9,
                                10,
                            ),
                            ("RESIZE_LABEL_AFTER", 1, "XB", 0, -1.2, 100, 600, 200, 100, 10),
                            ("STYLED", "Graph1"),
                        ]
                    )
        return {"ok": not interrupted, "log": _phase_b_records(records), "active_window": "Graph1"}

    monkeypatch.setattr(runtime, "run_labtalk", run)
    with pytest.raises(OriginMCPError, match="was not found"):
        impl.origin_style_layers(
            client,
            graph_name="Graph1",
            layers=[
                LayerStyleSpec(
                    layer_index=1, colormap=ColormapSpec(plot_index=2, palette="Missing.pal")
                )
            ],
        )
    assert len(scripts) == 2 and active_layer == 2 and not markers
    assert checked[-2:] == [r"C:\UFF\Palettes\Missing.pal", r"C:\Program\Palettes\Missing.pal"]

    mutation = "wrong_plot"
    with pytest.raises(OriginMCPError) as wrong_plot:
        impl.origin_style_layers(
            client,
            graph_name="Graph1",
            layers=[
                LayerStyleSpec(layer_index=1, colormap=ColormapSpec(plot_index=2, zmin=-3)),
            ],
        )
    assert wrong_plot.value.details["native_plot_type"] == 202

    layers = [
        LayerStyleSpec(
            layer_index=1,
            colormap=ColormapSpec(
                plot_index=2,
                diverging_stops=("#2166AC", "#FFFFFF", "#B2182B"),
                zmin=-3,
                zmax=3,
                num_major_levels=9,
                num_minor_levels=1,
            ),
        )
    ]
    page = PageResizeSpec(width_mm=50, height_mm=33)

    def style() -> StyleLayersResult:
        return impl.origin_style_layers(client, graph_name="Graph1", layers=layers, page_size=page)

    mutation = "project_switched"
    with pytest.raises(OriginMCPError) as changed:
        style()
    assert changed.value.details["stage"] == "palette_identity"
    assert not writes and journal is None and settings == original_cartesian_settings
    project = "a"
    markers.clear()  # In Origin these project-local datasets expire when the file closes.

    for replacement in ("graph_replaced", "layer_reordered", "plot_replaced"):
        mutation = replacement
        with pytest.raises(OriginMCPError) as replaced:
            style()
        assert replaced.value.details["stage"] == "palette_identity"
        assert not writes and journal is None and not markers
    uids = {(0, 0): 101, (1, 0): 201, (1, 2): 301}

    for mutation in ("preflight_lost", "directories_unreported", "all_unreachable"):
        with pytest.raises(OriginMCPError) as preflight:
            style()
        cleanup = "unverified" if mutation == "all_unreachable" else "verified"
        assert preflight.value.details["palette_cleanup"] == cleanup
        assert bool(markers) == (mutation == "all_unreachable") and not writes
    mutation = "apply_not_dispatched"
    with pytest.raises(OriginMCPError) as no_apply:
        style()
    assert no_apply.value.details["palette_cleanup"] == "verified"
    assert not markers and not writes

    for failed_mode in ("aborted", "unreachable"):
        mutation = failed_mode
        dims = (1000, 1000)
        calls = len(scripts)
        with pytest.raises(OriginMCPError) as partial:
            style()
        assert len(scripts) - calls == 3
        details = partial.value.details
        assert details["completed_layers"] == [1]
        assert details["verification"]["colormap"]["verified_layers"] == [1]
        assert details["canvas_resized"] is None
        if failed_mode == "aborted":
            assert details["canvas_change"] == "partial"
            assert details["resize_settings"] == "restored"
            assert settings == original_cartesian_settings and dims == (1181, 1000)
        else:
            assert details["canvas_change"] == "unknown"
            assert details["resize_settings"] == "unverified"
            assert settings == (4, 1, 3, 0) and journal is not None
        mutation = "success"
        calls = len(scripts)
        result = style()
        assert len(scripts) - calls == 2
        assert settings == original_cartesian_settings and dims == (1181, 780)
        assert result.page_width_mm == pytest.approx(50, abs=0.022)
        assert result.page_height_mm == pytest.approx(33, abs=0.022)
        assert result.label_drifts[0].changes == {"y": (-1, -1.2)}
        assert result.colormap_applied[1].palette_exists

    for bad_read in ("bad_palette_readback", "bad_resize_readback", "bad_final_font_readback"):
        mutation = bad_read
        with pytest.raises(OriginMCPError) as mismatch:
            style()
        details = mismatch.value.details
        assert details["completed_layers"] == [1]
        if bad_read == "bad_palette_readback":
            assert details["canvas_change"] == "confirmed"
            assert details["verification"]["resize"]["page_width_mm"] == pytest.approx(
                50, abs=0.022
            )
        elif bad_read == "bad_resize_readback":
            assert details["canvas_change"] == "partial"
            assert details["verification"]["colormap"]["verified_layers"] == [1]
        else:
            assert details["canvas_change"] == "confirmed"
            assert details["verification"]["colormap"]["verified_layers"] == [1]

    (pal,) = (tmp_path / "UFF" / "Palettes").glob("*.pal")
    data = pal.read_bytes()
    assert len(data) == 1052
    assert data[:24] == struct.pack("<4sI4s4sIHH", b"RIFF", 1044, b"PAL ", b"data", 1032, 768, 256)
    assert data[24:28] == bytes.fromhex("21 66 ac 00")
    assert data[536:540] == bytes.fromhex("ff ff ff 00")
    assert data[-8:] == bytes.fromhex("b2 18 2b 00 00 00 00 00")


def test_resize_journal_follows_graph_uid_after_rename(
    mock_bridge_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, runtime, *_ = mock_bridge_env
    aliases = {"Graph1": 101}
    modes = {101: (1, 0, 2, 1), 102: (6, 0, 1, 0)}
    journals: dict[int, tuple[int, int, int, int]] = {}
    interrupted = True
    layer_removed = False
    layer_readback = "missing"
    drop_begin = False
    calls = 0

    def run(script: str, **_: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if "RESIZE_RECOVERED" in script:
            if drop_begin:
                assert script.index("range2uid(__rs_named_ref$)") < script.index("win -a")
                assert script.index("[1] ==") < script.index("win -a")
                assert "win -a %(__rs_prior_window$)" in script
                return {"ok": True, "log": "", "active_window": "OtherWindow"}
            assert 'string __rs_journal$ = "_omcprUID101"' in script
            assert "uid2name(101)" in script
            raise OriginMCPError(ErrorCode.BRIDGE_UNREACHABLE, "recovery unavailable")
        match = re.search(r'string __omcp_win\$ = "(\w+)";', script)
        assert match
        name = match[1]
        uid = aliases[name]
        journal_lookup = '"_omcprUID$(__rs_graph_uid)"'
        assert script.index("range2uid(__rs_graph$)") < script.index(journal_lookup)
        assert script.index("if (%(__rs_journal$)[__rs_cell] != __rs_current_uid)") < script.index(
            "layer.fixed = __rs_fixed"
        )
        assert script.index("RESIZE_RECOVERY_PENDING") < script.index("page.width =")
        requested = re.search(r'__rs_confirm.CompareNoCase\("([0-9:,]+)"\)', script)
        if requested:
            assert script.index("RESIZE_CONFIRMATION_REJECTED") < script.index("page.kar =")
            assert script.index("__rs_present.Find") < script.index("RESIZE_ABANDONED")
        token = "101:1234:201"
        abandon = bool(
            requested and requested[1] == token and uid in journals and layer_readback == "missing"
        )
        if requested and uid not in journals:
            records: list[tuple[Any, ...]] = [("RESIZE_CONFIRMATION_REJECTED",)]
        elif layer_removed and uid in journals and not abandon:
            modes[uid] = (*modes[uid][:2], *journals[uid][2:])
            records = [
                ("RESIZE_PAGE_RECOVERED",),
                ("RESIZE_LAYER_PENDING", 201),
                ("RESIZE_RECOVERY_PENDING", 1000, 1000, 1181, 1000),
            ]
            if layer_readback == "missing":
                records.extend([("RESIZE_LAYER_MISSING", 201), ("RESIZE_CONFIRMATION", token)])
            if requested:
                records.append(("RESIZE_CONFIRMATION_REJECTED",))
        elif interrupted:
            journals[uid] = modes[uid]
            modes[uid] = (4, 1, 3, 0)
            records = (
                []
                if drop_begin
                else [
                    ("RESIZE_BEGIN", 1000, 1000, uid),
                    ("RESIZE_WIDTH", 1181),
                ]
            )
        else:
            saved = journals.pop(uid, modes[uid])
            modes[uid] = (*modes[uid][:2], *saved[2:]) if abandon else saved
            records = [
                ("RESIZE_BEGIN", 1000, 1000, uid),
                ("RESIZE_RESTORED", 1000, 1000, 1181, 780),
                ("RESIZE_PAGE", 1181, 780, 3, 1),
                ("RESIZE_LAYER_BEFORE", 1, 4, 0, 1, 2, 3, 4, 9, 10),
                ("RESIZE_LAYER_AFTER", 1, 4, 0, 1, 2, 3, 4, 9, 10),
                ("STYLED", name),
            ]
            if abandon:
                records.insert(0, ("RESIZE_ABANDONED", 201))
        return {"ok": not interrupted, "log": _phase_b_records(records), "active_window": name}

    monkeypatch.setattr(runtime, "run_labtalk", run)

    def resize(
        graph: str, *, height_mm: float = 33, confirmation: str | None = None
    ) -> StyleLayersResult:
        return impl.origin_style_layers(
            client,
            graph_name=graph,
            page_size=PageResizeSpec(
                width_mm=50, height_mm=height_mm, abandon_missing_recovery=confirmation
            ),
        )

    with pytest.raises(OriginMCPError) as initial:
        resize("Graph1")
    assert initial.value.details["resize_settings"] == "unverified" and calls == 2
    interrupted = False
    aliases.update(GraphRenamed=101, Graph1=102)
    assert resize("Graph1").page_width_mm == pytest.approx(50, abs=0.022)
    assert modes[102] == (6, 0, 1, 0) and modes[101] == (4, 1, 3, 0)
    assert resize("GraphRenamed").page_width_mm == pytest.approx(50, abs=0.022)
    assert modes[101] == (1, 0, 2, 1) and not journals and calls == 4

    interrupted = True
    with pytest.raises(OriginMCPError):
        resize("GraphRenamed")
    interrupted = False
    layer_removed = True
    modes[101] = (6, 0, 3, 0)  # The replacement layer has its own modes.
    with pytest.raises(OriginMCPError) as incomplete:
        resize("GraphRenamed", height_mm=42.333)
    assert modes[101] == (6, 0, 2, 1) and journals[101] == (1, 0, 2, 1)
    assert incomplete.value.details["pending_layer_uids"] == [201]
    assert incomplete.value.details["page_settings_restored"] and calls == 7
    assert incomplete.value.details["canvas_change"] == "not_started"
    assert incomplete.value.details["canvas_resized"] is False
    assert incomplete.value.details["observed_canvas_mm"] == [49.996, 42.333]
    token = incomplete.value.details["resize_recovery_confirmation"]
    assert token == "101:1234:201"

    for graph, value, state in [
        ("Graph1", token, "missing"),
        ("GraphRenamed", "101:1234:202", "missing"),
        ("GraphRenamed", token, "present_conflict"),
        ("GraphRenamed", token, "uncertain"),
    ]:
        layer_readback = state
        with pytest.raises(OriginMCPError) as rejected:
            resize(graph, confirmation=value)
        assert rejected.value.code == ErrorCode.INVALID_REQUEST
        assert rejected.value.details["canvas_change"] == "not_started"
        assert 101 in journals and modes[101] == (6, 0, 2, 1)
        if state != "missing":
            assert "resize_recovery_confirmation" not in rejected.value.details

    layer_readback = "missing"
    accepted = resize("GraphRenamed", confirmation=token)
    assert accepted.abandoned_layer_uids == [201] and accepted.page_height_mm == pytest.approx(
        33, abs=0.022
    )
    assert modes[101] == (6, 0, 2, 1) and not journals
    with pytest.raises(OriginMCPError, match="no longer matches"):
        resize("GraphRenamed", confirmation=token)

    interrupted = drop_begin = True
    with pytest.raises(OriginMCPError) as lost:
        resize("GraphRenamed")
    assert lost.value.details["canvas_change"] == "unknown"
