"""End-to-end offline tests of all 12 MCP tools over a real loopback TCP Mock Origin Bridge."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest

from origin_mcp.bridge.dispatcher import ThreadPumpDispatcher
from origin_mcp.bridge.installer import _make_minimal_png
from origin_mcp.bridge.server import OriginBridgeServer
from origin_mcp.bridge_client import OriginBridgeClient
from origin_mcp.labtalk import SENTINEL, mm_to_page_units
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
)
from origin_mcp.wsl_path import windows_to_wsl_path


class StatefulMockOriginRuntime:
    """Stateful mock simulating Origin 2027 LabTalk execution, pitfalls, and readbacks."""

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

        # Pre-populated project objects
        self.workbooks: dict[str, dict[str, Any]] = {
            "FeDOS1": {
                "long_name": "Fe_DOS",
                "folder": "/DOS",
                "rows": 5,
                "cols": [
                    {
                        "long_name": "Energy",
                        "units": "eV",
                        "comments": "",
                        "values": [-5.0, -2.5, 0.0, 2.5, 5.0],
                    },
                    {
                        "long_name": "DOS_0V",
                        "units": "states/eV",
                        "comments": "",
                        "values": [0.1, 0.8, 3.2, 1.1, 0.2],
                    },
                    {
                        "long_name": "DOS_1V",
                        "units": "states/eV",
                        "comments": "",
                        "values": [0.2, 0.9, 3.5, 1.2, 0.3],
                    },
                ],
            }
        }
        self.graphs: dict[str, dict[str, Any]] = {
            "Graph1": {
                "long_name": "SeedGraph",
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
                        "labels": {},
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
            "project_path": r"C:\Users\crack\work\sample.opju",
            "active_window": self.active_window,
            "active_folder": self.active_folder,
            "visible": True,
        }

    def eval_str(self, expr: str) -> str:
        return self.active_window if expr == "%H" else ""

    def eval_float(self, expr: str) -> float:
        return 10.40

    def run_labtalk(self, script: str, *, capture_log: bool = True) -> dict[str, Any]:
        self.executed_scripts.append(script)
        if re.search(r"(?:^|[;\s])save\b", script, re.IGNORECASE):
            self.saved_project_calls += 1

        logs: list[str] = []

        # Track folder switches
        pe_match = re.search(r'pe_cd\s+"([^"]+)"', script)
        if pe_match:
            self.active_folder = pe_match.group(1)

        # Track window activation
        win_a = re.search(r'win\s+-a\s+"([^"]+)"', script)
        if win_a:
            self.active_window = win_a.group(1)

        # 1. Project listing
        if f"{SENTINEL}|GRAPH|" in script:
            for gname, g in self.graphs.items():
                wu = mm_to_page_units(g["width_mm"], 3)
                hu = mm_to_page_units(g["height_mm"], 3)
                logs.append(
                    f"{SENTINEL}|GRAPH|{gname}|{g['long_name']}|{g['folder']}|{wu:.2f}|{hu:.2f}|3|{len(g['layers'])}"
                )
            for bname, b in self.workbooks.items():
                logs.append(
                    f"{SENTINEL}|BOOK|{bname}|{b['long_name']}|{b['folder']}|{b['rows']}|{len(b['cols'])}"
                )

        # 2. Import table (impASC)
        imp_match = re.search(r'impASC\s+fname:="([^"]+)"', script)
        if imp_match:
            win_path = imp_match.group(1)
            local_path = (
                windows_to_wsl_path(win_path)
                if ":" in win_path or win_path.startswith("\\\\")
                else Path(win_path)
            )
            # Parse CSV from staged file to verify real staging content!
            raw_lines = [
                ln.strip()
                for ln in local_path.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            headers = [h.strip() for h in raw_lines[0].split(",")]
            data_rows = [[float(v) for v in ln.split(",")] for ln in raw_lines[1:]]

            nb_match = re.search(r'newbook\s+name:="([^"]+)"', script)
            base_name = nb_match.group(1) if nb_match else "Book"
            self.book_counter += 1
            real_short_name = f"{base_name}{self.book_counter}"

            ln_match = re.search(r'page\.longname\$\s*=\s*"([^"]+)"', script)
            long_name = ln_match.group(1) if ln_match else real_short_name

            cols_data = []
            for ci, hdr in enumerate(headers):
                cols_data.append(
                    {
                        "long_name": hdr,
                        "units": "",
                        "comments": "",
                        "values": [row[ci] for row in data_rows],
                    }
                )
            self.workbooks[real_short_name] = {
                "long_name": long_name,
                "folder": self.active_folder,
                "rows": len(data_rows),
                "cols": cols_data,
            }
            self.active_window = real_short_name
            nrows = len(data_rows)
            ncols = len(cols_data)
            mid = max(1, (nrows + 1) // 2)
            logs.append(
                f"{SENTINEL}|IMPORT|{real_short_name}|{long_name}|{self.active_folder}|{nrows}|{ncols}"
            )
            for ci, c in enumerate(cols_data, start=1):
                logs.append(f"{SENTINEL}|COL|{ci}|{c['long_name']}|{c['units']}|{c['comments']}")
            if nrows >= 1 and ncols >= 2:
                logs.append(
                    f"{SENTINEL}|SAMPLE|first|1|{cols_data[0]['values'][0]}|{cols_data[1]['values'][0]}"
                )
                mid_x = cols_data[0]["values"][mid - 1]
                mid_y = cols_data[1]["values"][mid - 1]
                logs.append(f"{SENTINEL}|SAMPLE|mid|{mid}|{mid_x}|{mid_y}")
                logs.append(
                    f"{SENTINEL}|SAMPLE|last|{nrows}|{cols_data[0]['values'][-1]}|{cols_data[1]['values'][-1]}"
                )

        # 3. Edit worksheet
        if f"{SENTINEL}|WKS|" in script:
            book = self.workbooks[self.active_window]
            added = script.count("wks.addcol();")
            for _ in range(added):
                book["cols"].append(
                    {
                        "long_name": "Derived",
                        "units": "",
                        "comments": "",
                        "values": [0.0] * book["rows"],
                    }
                )
            # Apply Long Name metadata updates
            for m in re.finditer(r'col\((\d+)\)\[L\]\$\s*=\s*"([^"]*)"', script):
                idx = int(m.group(1)) - 1
                if 0 <= idx < len(book["cols"]):
                    book["cols"][idx]["long_name"] = m.group(2)
            for m in re.finditer(r'col\(\$\(__nc\)\)\[L\]\$\s*=\s*"([^"]*)"', script):
                book["cols"][-1]["long_name"] = m.group(1)
            for m in re.finditer(r'col\(\$\(__nc\)\)\[U\]\$\s*=\s*"([^"]*)"', script):
                book["cols"][-1]["units"] = m.group(1)
            # Apply full-row deletions
            for m in re.finditer(r"wdelrows\s+irng:=1:\$\(wks\.ncols\)\[(\d+):(\d+)\]", script):
                r1, r2 = int(m.group(1)), int(m.group(2))
                count = r2 - r1 + 1
                book["rows"] = max(0, book["rows"] - count)
                for c in book["cols"]:
                    del c["values"][r1 - 1 : r2]
            logs.append(f"{SENTINEL}|WKS|{self.active_window}|{book['rows']}|{len(book['cols'])}")
            for ci, c in enumerate(book["cols"], start=1):
                logs.append(f"{SENTINEL}|COL|{ci}|{c['long_name']}|{c['units']}|{c['comments']}")

        # 4. Compose figure
        if f"{SENTINEL}|COMPOSED|" in script:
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
                pm = re.search(r"layer\s+-i200\s+([A-Za-z0-9_]+);", line)
                if pm:
                    ds = pm.group(1)
                    actual_ds = self.inject_stale_dataset or ds
                    book_part = actual_ds.rsplit("_", 1)[0]
                    layers[curr_layer]["plots"].append((f"{book_part}_A", actual_ds))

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
                f"{SENTINEL}|COMPOSED|{gname}|{long_name}|{self.active_folder}|{wu:.2f}|{hu:.2f}|3|{len(layers)}"
            )
            for li, ldata in sorted(layers.items()):
                for pi, (x_ds, y_ds) in enumerate(ldata["plots"], start=1):
                    book_ref, y_col = y_ds.rsplit("_", 1)
                    book_obj = self.workbooks.get(book_ref)
                    if book_obj is not None:
                        col_idx = ord(y_col.upper()) - ord("A")
                        xs = book_obj["cols"][0]["values"]
                        ys = book_obj["cols"][col_idx]["values"]
                        npts = len(xs)
                        mid = (npts - 1) // 2
                        logs.append(
                            f"{SENTINEL}|BIND|{li}|{pi}|{x_ds}|{y_ds}|{npts}|{xs[0]}|{ys[0]}|{xs[mid]}|{ys[mid]}|{xs[-1]}|{ys[-1]}"
                        )
                    else:
                        logs.append(
                            f"{SENTINEL}|BIND|{li}|{pi}|{x_ds}|{y_ds}|3|0.0|0.0|1.0|99.0|2.0|0.0"
                        )

        # 5. Inspect graph
        if f"{SENTINEL}|PAGE|" in script:
            g = self.graphs[self.active_window]
            wu = mm_to_page_units(g["width_mm"], 3)
            hu = mm_to_page_units(g["height_mm"], 3)
            logs.append(
                f"{SENTINEL}|PAGE|{self.active_window}|{g['long_name']}|{g['folder']}|{wu:.2f}|{hu:.2f}|3|{len(g['layers'])}"
            )
            for li, ldata in sorted(g["layers"].items()):
                logs.append(
                    f"{SENTINEL}|LAYER|{li}|{ldata['left']}|{ldata['top']}|{ldata['width']}|{ldata['height']}|"
                    f"{ldata['fixed']}|{ldata['x_from']}|{ldata['x_to']}|{ldata['y_from']}|{ldata['y_to']}|"
                    f"{ldata['x_inc']}|{ldata['y_inc']}|{ldata['x_minor']}|{ldata['y_minor']}|"
                    f"{ldata['x_ticks']}|{ldata['y_ticks']}|{ldata['x_tl']}|{ldata['x_mtl']}|"
                    f"{ldata['y_tl']}|{ldata['y_mtl']}|{ldata['x_show']}|{ldata['y_show']}|{ldata['x_pt']}|{ldata['y_pt']}"
                )
                for pi, (x_ds, y_ds) in enumerate(ldata["plots"], start=1):
                    logs.append(
                        f"{SENTINEL}|PLOT|{li}|{pi}|{x_ds}|{y_ds}|5|-5.0|0.1|0.0|3.2|5.0|0.2"
                    )
                for lname, lobj in ldata["labels"].items():
                    logs.append(
                        f"{SENTINEL}|LABEL|{li}|{lname}|{lobj['x']}|{lobj['y']}|{lobj['fsize']}|{lobj['rotate']}|{lobj['attach']}"
                    )

        # 6. pfit2l stage 1
        if f"{SENTINEL}|PFIT2L|" in script:
            g = self.graphs[self.active_window]
            wu = mm_to_page_units(g["width_mm"], 3)
            hu = mm_to_page_units(g["height_mm"], 3)
            logs.append(f"{SENTINEL}|PFIT2L|{self.active_window}|{wu:.2f}|{hu:.2f}|3")

        # 7. Layer geometry readback for dy_mm
        if f"{SENTINEL}|LGEOM|" in script:
            g = self.graphs[self.active_window]
            for m in re.finditer(r"LGEOM\|(\d+)\|", script):
                li = int(m.group(1))
                ld = g["layers"][li]
                logs.append(f"{SENTINEL}|LGEOM|{li}|{ld['y_from']}|{ld['y_to']}|{ld['height']}")

        # 8. Place labels & readback
        if f"{SENTINEL}|LBLREAD|" in script:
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
                    # Simulate rightward drift on layers >= 2 if fault-injection enabled!
                    drift = self.inject_label_drift_x if curr_layer >= 2 else 0.0
                    g["layers"][curr_layer]["labels"][lname] = {
                        "attach": int(lm.group(2)),
                        "fsize": float(lm.group(3)),
                        "rotate": float(lm.group(4)),
                        "x": float(lm.group(5)) + drift,
                        "y": float(lm.group(6)),
                    }
            for m in re.finditer(r"LBLREAD\|(\d+)\|([A-Za-z_]\w*)\|", script):
                li = int(m.group(1))
                lname = m.group(2)
                lobj = g["layers"][li]["labels"][lname]
                logs.append(f"{SENTINEL}|LBLREAD|{li}|{lname}|{lobj['x']}|{lobj['y']}")

        # 9. Merge graphs
        if f"{SENTINEL}|MERGED|" in script:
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
                f"{SENTINEL}|MERGED|{gname}|{long_name}|{self.active_folder}|{wu:.2f}|{hu:.2f}|3|2"
            )

        # 10 & 11. Export graph (preview & final figure)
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
                windows_to_wsl_path(out_dir_win)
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

        if f"{SENTINEL}|EXPORT|" in script:
            g = self.graphs[self.active_window]
            wu = mm_to_page_units(g["width_mm"], 3)
            hu = mm_to_page_units(g["height_mm"], 3)
            logs.append(f"{SENTINEL}|EXPORT|{self.active_window}|{wu:.2f}|{hu:.2f}|3")

        return {
            "ok": True,
            "log": "\n".join(logs) + ("\n" if logs else ""),
            "elapsed_ms": 2.5,
            "active_window": self.active_window,
        }


@pytest.fixture
def mock_bridge_env(tmp_path: Path) -> Any:
    hs_path = tmp_path / "bridge.json"
    runtime = StatefulMockOriginRuntime()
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


def test_fastmcp_exposes_exact_12_tools(mock_bridge_env: Any) -> None:
    client, *_ = mock_bridge_env
    mcp = create_server(client=client)
    tools = asyncio.run(mcp.list_tools())
    registered = {t.name for t in tools}
    assert len(tools) == 12
    assert registered == set(TOOL_NAMES)


def test_all_12_tools_end_to_end_and_non_destructive_defaults(
    mock_bridge_env: Any,
    tmp_path: Path,
) -> None:
    client, runtime, _dispatcher, _server, _hs_path = mock_bridge_env
    staging_root = tmp_path / "staging"

    # 1. origin_status
    st = impl.origin_status(client)
    assert st.connected is True
    assert st.origin_version == "10.40"
    assert st.ui_healthy is True

    # 2. origin_list_project
    listing = impl.origin_list_project(client)
    assert len(listing.graphs) == 1
    assert listing.graphs[0].short_name == "Graph1"
    assert listing.graphs[0].width_mm == pytest.approx(180.0, abs=0.1)
    assert len(listing.workbooks) == 1
    assert listing.workbooks[0].short_name == "FeDOS1"

    # 3. origin_inspect_graph
    insp = impl.origin_inspect_graph(client, graph_name="Graph1")
    assert insp.nlayers == 2
    assert len(insp.layers) == 2
    assert insp.datasets[0].y_dataset == "FeDOS1_B"

    # 4. origin_import_table (stages CSV, imports via impASC, cleans up temp dir)
    csv_path = tmp_path / "Ni_DOS.csv"
    csv_path.write_text(
        "Energy,DOS_0V,DOS_1V\n-5.0,0.1,0.2\n0.0,2.4,2.8\n5.0,0.3,0.4\n", encoding="utf-8"
    )
    imp = impl.origin_import_table(
        client,
        source_path=str(csv_path),
        folder="/DOS/Import",
        book_name="NiDOS",
        long_name="Ni_DOS",
        staging_root=staging_root,
    )
    assert imp.short_name == "NiDOS1"
    assert imp.rows == 3
    assert imp.cols == 3
    assert len(imp.sample_points) == 3
    assert imp.sample_points[1].y == pytest.approx(2.4)
    # Staging directory must be completely cleaned up!
    assert list(staging_root.iterdir()) == []

    # 5. origin_edit_worksheet (safe derived column + full-row delete across all cols)
    edited = impl.origin_edit_worksheet(
        client,
        book_name="NiDOS1",
        derived_columns=[
            DerivedColumnSpec(formula="col(B) * 1000", long_name="DOS_mStates", units="mStates/eV")
        ],
        column_metadata=[
            ColumnMetadataSpec(column="A", long_name="E - E_F", units="eV", designation="X")
        ],
        delete_rows=[RowRangeSpec(start_row=3, end_row=3)],
    )
    assert edited.cols == 4
    assert edited.rows == 2
    assert edited.derived_columns_added == 1
    assert edited.rows_deleted == 1
    assert "wdelrows irng:=1:$(wks.ncols)[3:3];" in runtime.executed_scripts[-1]

    # 6. origin_compose_figure (verifies dataset bindings on readback)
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
                        y_col="B",
                        expected_x_first=-5.0,
                        expected_x_mid=0.0,
                        expected_y_mid=3.2,
                        expected_x_last=5.0,
                    )
                ],
            ),
            LayerComposeSpec(
                layer_index=2,
                left_mm=50.0,
                top_mm=5.6,
                width_mm=33.0,
                height_mm=33.0,
                plots=[PlotBindingSpec(book_short_name="FeDOS1", y_col="C", expected_y_mid=3.5)],
            ),
        ],
    )
    assert composed.nlayers == 2
    assert len(composed.verified_bindings) == 2

    # 7. origin_style_layers (with corner minor-tick verification)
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
    assert len(styled.corner_tick_checks) == 2
    assert all(c.lands_on_minor_tick for c in styled.corner_tick_checks)
    assert styled.warnings == []

    # 8. origin_place_labels with run_pfit2l_first=True AND dy_mm across differing Y-spans
    scripts_before = len(runtime.executed_scripts)
    placed = impl.origin_place_labels(
        client,
        graph_name="Graph1",
        run_pfit2l_first=True,
        labels=[
            LabelSpec(layer_index=1, name="xT1", text=r"\b(Energy (eV))", x=0.0, dy_mm=5.5),
            LabelSpec(layer_index=2, name="xT2", text=r"\b(Energy (eV))", x=0.0, dy_mm=5.5),
        ],
    )
    assert placed.pfit2l_executed is True
    assert placed.round_trips == 3  # Stage 1 pfit2l + LGEOM read + Stage 2/3 label place+readback
    new_scripts = runtime.executed_scripts[scripts_before:]
    # Assert Stage 1 ran pfit2l ALONE and Stage 2 had ZERO pfit2l calls!
    assert "pfit2l margin:=tight;" in new_scripts[0]
    assert "label -s" not in new_scripts[0]
    assert "pfit2l" not in new_scripts[-1]
    assert "label -s -n xT1" in new_scripts[-1]
    # Verify physical dy_mm produced different data-coord y on L1 ([-0.5,4.5]) vs L2 ([-0.1,0.7])
    assert placed.labels[0].target_y == pytest.approx(-0.5 - 5.0 * (5.5 / 33.0), abs=1e-4)
    assert placed.labels[1].target_y == pytest.approx(-0.1 - 0.8 * (5.5 / 33.0), abs=1e-4)

    # 9. origin_merge_graphs (non-destructive keep_sources=True default + char(10)$ delimiter)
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
    assert prev.width_cm == pytest.approx(18.0, abs=0.1)

    # 11. origin_export_figure (default PNG-only; explicit PDF supported)
    png_out = tmp_path / "final.png"
    exp_png = impl.origin_export_figure(
        client,
        graph_name="Graph1",
        output_path=str(png_out),
        dpi=300,
        staging_root=staging_root,
    )
    assert exp_png.format == "png"
    assert Path(exp_png.output_path).is_file()
    assert exp_png.pixel_width is not None and exp_png.pixel_width > 2000

    pdf_out = tmp_path / "final.pdf"
    exp_pdf = impl.origin_export_figure(
        client,
        graph_name="Graph1",
        output_path=str(pdf_out),
        fmt="pdf",
        staging_root=staging_root,
    )
    assert exp_pdf.format == "pdf"
    assert Path(exp_pdf.output_path).read_bytes().startswith(b"%PDF")

    # 12. origin_run_labtalk (rejects unsafe script by default, allows safe script)
    with pytest.raises(OriginMCPError) as lt_err:
        impl.origin_run_labtalk(client, script="pfit2l margin:=2;")
    assert lt_err.value.code == ErrorCode.LABTALK_SYNTAX_ERROR

    lt_ok = impl.origin_run_labtalk(client, script='type "clean";')
    assert lt_ok.ok is True

    # Non-destructive guarantee: NEVER auto-saved or overwrote the .opju project!
    assert runtime.saved_project_calls == 0


def test_stale_dataset_binding_mismatch_rejected(mock_bridge_env: Any) -> None:
    """Pitfall 3 regression: stale dataset in Origin memory is rejected immediately."""
    client, runtime, *_ = mock_bridge_env
    runtime.inject_stale_dataset = "FeDOS_B"  # Missing '1' counter!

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


def test_label_drift_detected_and_raised(mock_bridge_env: Any) -> None:
    """Pitfall 13/14 regression: rightward label drift on layer 2 raises LABEL_DRIFT_DETECTED."""
    client, runtime, *_ = mock_bridge_env
    runtime.inject_label_drift_x = 1.75  # Simulate pfit2l rightward drift on layer 2

    with pytest.raises(OriginMCPError) as exc_info:
        impl.origin_place_labels(
            client,
            graph_name="Graph1",
            labels=[
                LabelSpec(layer_index=1, name="leg1", text="0 V", x=2.8, y=4.0),
                LabelSpec(layer_index=2, name="leg2", text="0 V", x=2.8, y=0.5),
            ],
            drift_tolerance=1e-3,
        )
    assert exc_info.value.code == ErrorCode.LABEL_DRIFT_DETECTED
    drifted = exc_info.value.details["drifted"]
    assert len(drifted) == 1
    assert drifted[0]["name"] == "leg2"
    assert drifted[0]["dx"] == pytest.approx(1.75)


def test_modal_dialog_freeze_returns_origin_ui_blocked_and_clean_stop(
    mock_bridge_env: Any,
) -> None:
    """Pitfall 17 regression: modal dialog triggers ORIGIN_UI_BLOCKED; stop_bridge cleans up."""
    client, _runtime, dispatcher, server, hs_path = mock_bridge_env

    dispatcher.pause(modal_dialog_title="Origin - Save Changes?")
    with pytest.raises(OriginMCPError) as exc_info:
        impl.origin_status(client, timeout_s=0.3)
    assert exc_info.value.code == ErrorCode.ORIGIN_UI_BLOCKED

    # Graceful stop still succeeds even while UI is paused, and deletes bridge.json!
    stopped = impl.origin_status(client, stop_bridge=True)
    assert stopped.stopped is True
    assert stopped.connected is False

    import time

    deadline = time.monotonic() + 2.0
    while hs_path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not hs_path.exists()
    assert not server.is_running
