"""Deterministic implementations for all 12 Origin MCP tools."""

from __future__ import annotations

import math
import shutil
import tempfile
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from origin_mcp.bridge_client import OriginBridgeClient
from origin_mcp.labtalk import (
    SENTINEL,
    CornerTickCheckResult,
    assert_labtalk_safe,
    build_export_graph_script,
    build_import_table_script,
    build_inspect_graph_script,
    build_list_project_script,
    build_merge_graph_list,
    build_pfit2l_script,
    column_index_to_letter,
    column_letter_to_index,
    compute_physical_offset_y,
    escape_labtalk_string,
    hex_to_labtalk_color,
    page_units_to_mm,
    pt_to_curve_width,
    sanitize_labtalk_identifier,
    tick_mode_to_bitmask,
    validate_corner_minor_tick,
)
from origin_mcp.protocol import ErrorCode, OriginMCPError
from origin_mcp.tools.models import (
    ColumnDesignation,
    ColumnMetadataSpec,
    ColumnSummary,
    ComposeFigureResult,
    DerivedColumnSpec,
    EditWorksheetResult,
    ExportFigureResult,
    ExportFormat,
    GraphInspection,
    GraphLabelInfo,
    GraphSummary,
    ImportTableResult,
    LabelSpec,
    LayerComposeSpec,
    LayerInfo,
    LayerStyleSpec,
    MergeDirection,
    MergeGraphsResult,
    PfitMargin,
    PlacedLabelVerification,
    PlaceLabelsResult,
    PlottedDatasetInfo,
    ProjectListing,
    RenderPreviewResult,
    RowRangeSpec,
    RunLabTalkResult,
    SampledPoint,
    StatusResult,
    StyleLayersResult,
    WorkbookSummary,
)
from origin_mcp.wsl_path import (
    is_windows_path,
    read_png_dimensions,
    stage_file_for_origin,
    stage_output_dir,
    windows_to_wsl_path,
)

_DESIGNATION_CODE: dict[ColumnDesignation, int] = {
    "Y": 1,
    "Label": 2,
    "YErr": 3,
    "X": 4,
    "Disregard": 5,
    "Z": 6,
    "XErr": 7,
}


def _parse_sentinel_records(log_text: str) -> list[list[str]]:
    """Extract all ``__OMCP__|...`` structured records from captured LabTalk output."""
    records: list[list[str]] = []
    prefix = f"{SENTINEL}|"
    for raw_line in log_text.splitlines():
        line = raw_line.strip()
        if not line.startswith(prefix):
            continue
        records.append(line.split("|")[1:])
    return records


def _safe_float(value: str, default: float = 0.0) -> float:
    try:
        parsed = float(value)
        return default if math.isnan(parsed) else parsed
    except (ValueError, TypeError):
        return default


def _safe_int(value: str, default: int = 0) -> int:
    try:
        return round(float(value))
    except (ValueError, TypeError):
        return default


def _split_dataset_ref(dataset_name: str) -> tuple[str, str]:
    """Split ``BookShortName_Col`` (or ``[Book]Sheet!Col``) into ``(book, col)``."""
    cleaned = dataset_name.strip()
    if "_" in cleaned:
        book, col = cleaned.rsplit("_", 1)
        return book, col
    return cleaned, ""


def _resolve_col_letter(col_spec: int | str) -> tuple[int, str]:
    if isinstance(col_spec, int):
        return col_spec, column_index_to_letter(col_spec)
    cleaned = col_spec.strip()
    if cleaned.isdigit():
        idx = int(cleaned)
        return idx, column_index_to_letter(idx)
    idx = column_letter_to_index(cleaned)
    return idx, cleaned.upper()


# ---------------------------------------------------------------------------
# 1. origin_status
# ---------------------------------------------------------------------------


def origin_status(
    client: OriginBridgeClient,
    *,
    stop_bridge: bool = False,
    timeout_s: float = 5.0,
) -> StatusResult:
    """Check bridge connectivity, Origin version, active project/window, or stop bridge."""
    handshake = client.load_handshake()
    hb = client.heartbeat(timeout=min(timeout_s, 2.0))

    if stop_bridge:
        client.stop_bridge(timeout=min(timeout_s, 3.0))
        return StatusResult(
            connected=False,
            stopped=True,
            origin_version=hb.origin_version,
            ui_healthy=not hb.ui_blocked,
            ui_blocked=hb.ui_blocked,
            modal_dialog_title=hb.modal_dialog_title,
            queue_depth=hb.queue_depth,
            uptime_s=hb.uptime_s,
            host=handshake.host,
            port=handshake.port,
            pid=hb.pid,
            handshake_path=str(client.handshake_path),
        )

    if hb.ui_blocked:
        raise OriginMCPError(
            ErrorCode.ORIGIN_UI_BLOCKED,
            (
                "Origin's UI thread is currently blocked by a modal dialog"
                + (f": {hb.modal_dialog_title!r}" if hb.modal_dialog_title else ".")
            ),
            details={"heartbeat": hb.model_dump(mode="json")},
            hint=(
                "Dismiss the modal dialog inside Origin, then retry or call "
                "origin_status(stop_bridge=True) before closing Origin."
            ),
        )

    st = client.status(timeout=timeout_s)
    return StatusResult(
        connected=True,
        stopped=False,
        origin_version=str(st.get("origin_version") or hb.origin_version),
        project_path=str(st.get("project_path") or ""),
        active_window=str(st.get("active_window") or ""),
        active_folder=str(st.get("active_folder") or ""),
        visible=bool(st.get("visible", True)),
        ui_healthy=not hb.ui_blocked,
        ui_blocked=hb.ui_blocked,
        modal_dialog_title=hb.modal_dialog_title,
        queue_depth=hb.queue_depth,
        uptime_s=hb.uptime_s,
        host=handshake.host,
        port=handshake.port,
        pid=hb.pid,
        handshake_path=str(client.handshake_path),
    )


# ---------------------------------------------------------------------------
# 2. origin_list_project
# ---------------------------------------------------------------------------


def origin_list_project(client: OriginBridgeClient) -> ProjectListing:
    """List all graphs and workbooks in the active Origin project with exact PE folder paths."""
    script = build_list_project_script()
    res = client.run_labtalk(script, capture_log=True)
    records = _parse_sentinel_records(str(res.get("log") or ""))

    graphs: list[GraphSummary] = []
    workbooks: list[WorkbookSummary] = []
    for rec in records:
        kind = rec[0] if rec else ""
        if kind == "GRAPH" and len(rec) >= 8:
            unit = _safe_int(rec[6], 3)
            w_raw = _safe_float(rec[4])
            h_raw = _safe_float(rec[5])
            graphs.append(
                GraphSummary(
                    short_name=rec[1],
                    long_name=rec[2],
                    folder=rec[3],
                    width_mm=round(page_units_to_mm(w_raw, unit), 3),
                    height_mm=round(page_units_to_mm(h_raw, unit), 3),
                    page_unit=unit,
                    nlayers=_safe_int(rec[7], 1),
                )
            )
        elif kind == "BOOK" and len(rec) >= 6:
            workbooks.append(
                WorkbookSummary(
                    short_name=rec[1],
                    long_name=rec[2],
                    folder=rec[3],
                    maxrows=_safe_int(rec[4], 0),
                    ncols=_safe_int(rec[5], 0),
                )
            )

    return ProjectListing(graphs=graphs, workbooks=workbooks)


# ---------------------------------------------------------------------------
# 3. origin_inspect_graph
# ---------------------------------------------------------------------------


def origin_inspect_graph(client: OriginBridgeClient, *, graph_name: str) -> GraphInspection:
    """Inspect a graph's exact physical layer geometry, axis ticks, plotted datasets, and labels."""
    script = build_inspect_graph_script(graph_name)
    res = client.run_labtalk(script, capture_log=True)
    records = _parse_sentinel_records(str(res.get("log") or ""))

    page_info: dict[str, Any] | None = None
    layers: list[LayerInfo] = []
    datasets: list[PlottedDatasetInfo] = []
    labels: list[GraphLabelInfo] = []

    for rec in records:
        kind = rec[0] if rec else ""
        if kind == "PAGE" and len(rec) >= 8:
            unit = _safe_int(rec[6], 3)
            page_info = {
                "short_name": rec[1],
                "long_name": rec[2],
                "folder": rec[3],
                "width_mm": round(page_units_to_mm(_safe_float(rec[4]), unit), 3),
                "height_mm": round(page_units_to_mm(_safe_float(rec[5]), unit), 3),
                "page_unit": unit,
                "nlayers": _safe_int(rec[7], 0),
            }
        elif kind == "LAYER" and len(rec) >= 24:
            layers.append(
                LayerInfo(
                    layer_index=_safe_int(rec[1], 1),
                    left_mm=round(_safe_float(rec[2]), 3),
                    top_mm=round(_safe_float(rec[3]), 3),
                    width_mm=round(_safe_float(rec[4]), 3),
                    height_mm=round(_safe_float(rec[5]), 3),
                    fixed=_safe_int(rec[6], 0),
                    x_from=_safe_float(rec[7]),
                    x_to=_safe_float(rec[8]),
                    y_from=_safe_float(rec[9]),
                    y_to=_safe_float(rec[10]),
                    x_inc=_safe_float(rec[11]),
                    y_inc=_safe_float(rec[12]),
                    x_minor_ticks=_safe_int(rec[13], 0),
                    y_minor_ticks=_safe_int(rec[14], 0),
                    x_ticks=_safe_int(rec[15], 0),
                    y_ticks=_safe_int(rec[16], 0),
                    x_tick_length_pt=_safe_float(rec[17]),
                    x_mtick_length_pt=_safe_float(rec[18]),
                    y_tick_length_pt=_safe_float(rec[19]),
                    y_mtick_length_pt=_safe_float(rec[20]),
                    x_show_labels=_safe_int(rec[21], 1),
                    y_show_labels=_safe_int(rec[22], 1),
                    x_label_pt=_safe_float(rec[23]),
                    y_label_pt=_safe_float(rec[24]) if len(rec) > 24 else _safe_float(rec[23]),
                )
            )
        elif kind == "PLOT" and len(rec) >= 12:
            x_ds = rec[3]
            y_ds = rec[4]
            n_pts = _safe_int(rec[5], 0)
            mid_row = max(1, (n_pts + 1) // 2)
            book, y_col = _split_dataset_ref(y_ds)
            _, x_col = _split_dataset_ref(x_ds)
            samples = [
                SampledPoint(position="first", row=1, x=_safe_float(rec[6]), y=_safe_float(rec[7])),
                SampledPoint(
                    position="mid", row=mid_row, x=_safe_float(rec[8]), y=_safe_float(rec[9])
                ),
                SampledPoint(
                    position="last",
                    row=max(1, n_pts),
                    x=_safe_float(rec[10]),
                    y=_safe_float(rec[11]),
                ),
            ]
            datasets.append(
                PlottedDatasetInfo(
                    layer_index=_safe_int(rec[1], 1),
                    plot_index=_safe_int(rec[2], 1),
                    x_dataset=x_ds,
                    y_dataset=y_ds,
                    book_short_name=book,
                    x_col=x_col,
                    y_col=y_col,
                    n_points=n_pts,
                    samples=samples,
                )
            )
        elif kind == "LABEL" and len(rec) >= 8:
            labels.append(
                GraphLabelInfo(
                    layer_index=_safe_int(rec[1], 1),
                    name=rec[2],
                    x=_safe_float(rec[3]),
                    y=_safe_float(rec[4]),
                    fsize=_safe_float(rec[5]),
                    rotate=_safe_float(rec[6]),
                    attach=_safe_int(rec[7], 2),
                )
            )

    if page_info is None:
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            f"Graph '{graph_name}' could not be inspected (no PAGE readback returned).",
            details={"graph_name": graph_name, "log": res.get("log", "")},
        )

    return GraphInspection(
        short_name=page_info["short_name"],
        long_name=page_info["long_name"],
        folder=page_info["folder"],
        width_mm=page_info["width_mm"],
        height_mm=page_info["height_mm"],
        page_unit=page_info["page_unit"],
        nlayers=page_info["nlayers"],
        layers=layers,
        datasets=datasets,
        labels=labels,
    )


# ---------------------------------------------------------------------------
# 4. origin_import_table
# ---------------------------------------------------------------------------


def origin_import_table(
    client: OriginBridgeClient,
    *,
    source_path: str,
    folder: str | None = None,
    book_name: str = "Data",
    long_name: str | None = None,
    sparklines: bool = False,
    staging_root: Path | None = None,
) -> ImportTableResult:
    """Stage a table to Windows Temp, import via ``impASC``, verify rows/samples, and clean up."""
    with stage_file_for_origin(source_path, staging_root=staging_root) as staged:
        script = build_import_table_script(
            windows_path=staged.staged_windows_path,
            folder=folder,
            book_name=book_name,
            long_name=long_name,
            sparklines=sparklines,
        )
        res = client.run_labtalk(script, capture_log=True)

    records = _parse_sentinel_records(str(res.get("log") or ""))
    imp_rec: list[str] | None = None
    columns: list[ColumnSummary] = []
    samples: list[SampledPoint] = []

    for rec in records:
        kind = rec[0] if rec else ""
        if kind == "IMPORT" and len(rec) >= 6:
            imp_rec = rec
        elif kind == "COL" and len(rec) >= 5:
            idx = _safe_int(rec[1], 1)
            columns.append(
                ColumnSummary(
                    index=idx,
                    letter=column_index_to_letter(idx),
                    long_name=rec[2],
                    units=rec[3],
                    comments=rec[4],
                )
            )
        elif kind == "SAMPLE" and len(rec) >= 5:
            pos = rec[1]
            if pos in ("first", "mid", "last"):
                samples.append(
                    SampledPoint(
                        position=pos,  # type: ignore[arg-type]
                        row=_safe_int(rec[2], 1),
                        x=_safe_float(rec[3]),
                        y=_safe_float(rec[4]),
                    )
                )

    if imp_rec is None:
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            f"Table import failed for '{source_path}': no IMPORT verification record returned.",
            details={"source_path": source_path, "log": res.get("log", "")},
        )

    rows = _safe_int(imp_rec[4], 0)
    cols = _safe_int(imp_rec[5], 0)
    if rows <= 0 or cols <= 0:
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            f"Imported workbook '{imp_rec[1]}' is empty (rows={rows}, cols={cols}).",
            details={"short_name": imp_rec[1], "rows": rows, "cols": cols},
        )

    return ImportTableResult(
        short_name=imp_rec[1],
        long_name=imp_rec[2],
        folder=imp_rec[3],
        rows=rows,
        cols=cols,
        columns=columns,
        sample_points=samples,
        source_path=source_path,
    )


# ---------------------------------------------------------------------------
# 5. origin_edit_worksheet
# ---------------------------------------------------------------------------


def origin_edit_worksheet(
    client: OriginBridgeClient,
    *,
    book_name: str,
    sheet_index: int = 1,
    derived_columns: Sequence[DerivedColumnSpec] = (),
    column_metadata: Sequence[ColumnMetadataSpec] = (),
    delete_rows: Sequence[RowRangeSpec] = (),
) -> EditWorksheetResult:
    """Safely derive columns, update metadata/designations, and delete full rows across all cols."""
    lines: list[str] = [
        f'win -a "{escape_labtalk_string(book_name)}";',
        f"page.active = {sheet_index};",
    ]

    for spec in derived_columns:
        lines.append("wks.addcol();")
        lines.append("int __nc = wks.ncols;")
        formula_clean = spec.formula.strip().rstrip(";")
        lines.append(f"col($(__nc)) = {formula_clean};")
        if spec.long_name is not None:
            lines.append(f'col($(__nc))[L]$ = "{escape_labtalk_string(spec.long_name)}";')
        if spec.units is not None:
            lines.append(f'col($(__nc))[U]$ = "{escape_labtalk_string(spec.units)}";')
        if spec.comments is not None:
            lines.append(f'col($(__nc))[C]$ = "{escape_labtalk_string(spec.comments)}";')
        desig_code = _DESIGNATION_CODE[spec.designation]
        lines.append(f"wks.col = __nc; wks.col.type = {desig_code};")

    for meta in column_metadata:
        col_idx, _ = _resolve_col_letter(meta.column)
        if meta.long_name is not None:
            lines.append(f'col({col_idx})[L]$ = "{escape_labtalk_string(meta.long_name)}";')
        if meta.units is not None:
            lines.append(f'col({col_idx})[U]$ = "{escape_labtalk_string(meta.units)}";')
        if meta.comments is not None:
            lines.append(f'col({col_idx})[C]$ = "{escape_labtalk_string(meta.comments)}";')
        if meta.designation is not None:
            desig_code = _DESIGNATION_CODE[meta.designation]
            lines.append(f"wks.col{col_idx}.type = {desig_code};")

    # Sort descending so deleting earlier rows never shifts subsequent ranges.
    total_deleted = 0
    for rng in sorted(delete_rows, key=lambda r: (r.start_row, r.end_row), reverse=True):
        lines.append(f"wdelrows irng:=1:$(wks.ncols)[{rng.start_row}:{rng.end_row}];")
        total_deleted += rng.end_row - rng.start_row + 1

    lines.extend(
        [
            "int __nrows = wks.maxrows;",
            "int __ncols = wks.ncols;",
            f'type "{SENTINEL}|WKS|%(page.name$)|$(__nrows)|$(__ncols)";',
            "for (int __ci = 1; __ci <= __ncols; __ci++) {",
            f'    type "{SENTINEL}|COL|$(__ci)|%(col($(__ci))[L]$)|'
            '%(col($(__ci))[U]$)|%(col($(__ci))[C]$)";',
            "}",
        ]
    )
    script = "\n".join(lines) + "\n"
    assert_labtalk_safe(script)

    res = client.run_labtalk(script, capture_log=True)
    records = _parse_sentinel_records(str(res.get("log") or ""))

    wks_rec: list[str] | None = None
    columns: list[ColumnSummary] = []
    for rec in records:
        kind = rec[0] if rec else ""
        if kind == "WKS" and len(rec) >= 4:
            wks_rec = rec
        elif kind == "COL" and len(rec) >= 5:
            idx = _safe_int(rec[1], 1)
            columns.append(
                ColumnSummary(
                    index=idx,
                    letter=column_index_to_letter(idx),
                    long_name=rec[2],
                    units=rec[3],
                    comments=rec[4],
                )
            )

    if wks_rec is None:
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            f"Worksheet edit on '{book_name}' returned no WKS confirmation.",
            details={"book_name": book_name, "log": res.get("log", "")},
        )

    return EditWorksheetResult(
        book_name=wks_rec[1],
        sheet_index=sheet_index,
        rows=_safe_int(wks_rec[2], 0),
        cols=_safe_int(wks_rec[3], 0),
        derived_columns_added=len(derived_columns),
        rows_deleted=total_deleted,
        columns=columns,
    )


# ---------------------------------------------------------------------------
# 6. origin_compose_figure
# ---------------------------------------------------------------------------


def origin_compose_figure(
    client: OriginBridgeClient,
    *,
    layers: Sequence[LayerComposeSpec],
    folder: str | None = None,
    long_name: str | None = None,
    template: str = "origin",
    fit_page: bool = False,
) -> ComposeFigureResult:
    """Build a multi-layer physical-size figure and assert exact dataset bindings on readback."""
    if not layers:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "origin_compose_figure requires at least one layer specification.",
        )

    ordered = sorted(layers, key=lambda spec: spec.layer_index)
    max_layer = max(spec.layer_index for spec in ordered)

    lines: list[str] = []
    if folder:
        lines.append(f'pe_cd "{escape_labtalk_string(folder)}";')
    lines.append(f"win -t p {escape_labtalk_string(template)};")
    lines.append("string __gn$ = page.name$;")
    if long_name:
        lines.append(f'page.longname$ = "{escape_labtalk_string(long_name)}";')

    if max_layer > 1:
        lines.append(f"for (int __li = 2; __li <= {max_layer}; __li++) {{")
        lines.append("    layadd;")
        lines.append("}")

    for spec in ordered:
        lines.append(f"layer -s {spec.layer_index};")
        lines.append("layer.unit = 4;")
        lines.append("layer.fixed = 1;")
        lines.append(
            f"layer.left = {spec.left_mm:.4f}; layer.top = {spec.top_mm:.4f}; "
            f"layer.width = {spec.width_mm:.4f}; layer.height = {spec.height_mm:.4f};"
        )
        for plot in spec.plots:
            _, y_letter = _resolve_col_letter(plot.y_col)
            dataset_ref = f"{plot.book_short_name}_{y_letter}"
            lines.append(f"layer -i200 {dataset_ref};")

    if fit_page:
        lines.append("pfit2l margin:=tight;")

    # Mandatory readback of every plotted dataset to detect stale/wrong datasets immediately.
    lines.append('string __gfp$ = "";')
    lines.append("pe_path page:=page.name$ path:=__gfp$;")
    lines.append(
        f'type "{SENTINEL}|COMPOSED|%(__gn$)|%(page.longname$)|%(__gfp$)|'
        '$(page.width)|$(page.height)|$(page.unit)|$(page.nlayers)";'
    )
    for spec in ordered:
        lines.append(f"layer -s {spec.layer_index};")
        for p_idx in range(1, len(spec.plots) + 1):
            lines.append(f"layer.plot = {p_idx};")
            lines.append('string __yn$ = "%C";')
            lines.append('string __xn$ = "%(xof(%C))";')
            lines.append("int __npts = count(%C, 1);")
            lines.append("int __mid = int((__npts + 1) / 2);")
            lines.append("if (__mid < 1) __mid = 1;")
            lines.append(
                f'type "{SENTINEL}|BIND|{spec.layer_index}|{p_idx}|%(__xn$)|%(__yn$)|$(__npts)|'
                f'$(xof(%C)[1])|$(%C[1])|$(xof(%C)[__mid])|$(%C[__mid])|$(xof(%C)[__npts])|$(%C[__npts])";'
            )

    script = "\n".join(lines) + "\n"
    assert_labtalk_safe(script)

    res = client.run_labtalk(script, capture_log=True)
    records = _parse_sentinel_records(str(res.get("log") or ""))

    composed_rec: list[str] | None = None
    bindings_by_key: dict[tuple[int, int], PlottedDatasetInfo] = {}

    for rec in records:
        kind = rec[0] if rec else ""
        if kind == "COMPOSED" and len(rec) >= 8:
            composed_rec = rec
        elif kind == "BIND" and len(rec) >= 12:
            li = _safe_int(rec[1], 1)
            pi = _safe_int(rec[2], 1)
            x_ds = rec[3]
            y_ds = rec[4]
            n_pts = _safe_int(rec[5], 0)
            mid_row = max(1, (n_pts + 1) // 2)
            book, y_col = _split_dataset_ref(y_ds)
            _, x_col = _split_dataset_ref(x_ds)
            bindings_by_key[(li, pi)] = PlottedDatasetInfo(
                layer_index=li,
                plot_index=pi,
                x_dataset=x_ds,
                y_dataset=y_ds,
                book_short_name=book,
                x_col=x_col,
                y_col=y_col,
                n_points=n_pts,
                samples=[
                    SampledPoint(
                        position="first", row=1, x=_safe_float(rec[6]), y=_safe_float(rec[7])
                    ),
                    SampledPoint(
                        position="mid", row=mid_row, x=_safe_float(rec[8]), y=_safe_float(rec[9])
                    ),
                    SampledPoint(
                        position="last",
                        row=max(1, n_pts),
                        x=_safe_float(rec[10]),
                        y=_safe_float(rec[11]),
                    ),
                ],
            )

    if composed_rec is None:
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            "origin_compose_figure received no COMPOSED readback from Origin.",
            details={"log": res.get("log", "")},
        )

    verified: list[PlottedDatasetInfo] = []
    mismatches: list[dict[str, Any]] = []
    for spec in ordered:
        for p_idx, plot in enumerate(spec.plots, start=1):
            _, expected_y_col = _resolve_col_letter(plot.y_col)
            _, expected_x_col = _resolve_col_letter(plot.x_col)
            actual = bindings_by_key.get((spec.layer_index, p_idx))
            if actual is None:
                mismatches.append(
                    {
                        "layer": spec.layer_index,
                        "plot": p_idx,
                        "reason": "missing_readback",
                        "expected_dataset": f"{plot.book_short_name}_{expected_y_col}",
                    }
                )
                continue

            expected_y_ref = f"{plot.book_short_name}_{expected_y_col}"
            if actual.y_dataset.lower() != expected_y_ref.lower():
                mismatches.append(
                    {
                        "layer": spec.layer_index,
                        "plot": p_idx,
                        "reason": "dataset_name_mismatch",
                        "expected": expected_y_ref,
                        "actual": actual.y_dataset,
                    }
                )
            elif actual.x_col and actual.x_col.lower() != expected_x_col.lower():
                mismatches.append(
                    {
                        "layer": spec.layer_index,
                        "plot": p_idx,
                        "reason": "x_column_mismatch",
                        "expected_x_col": expected_x_col,
                        "actual_x_col": actual.x_col,
                    }
                )
            elif actual.n_points <= 0:
                mismatches.append(
                    {
                        "layer": spec.layer_index,
                        "plot": p_idx,
                        "reason": "empty_dataset",
                        "actual": actual.y_dataset,
                    }
                )
            else:
                sample_map = {pt.position: pt for pt in actual.samples}
                checks = [
                    ("x_first", plot.expected_x_first, sample_map["first"].x),
                    ("x_mid", plot.expected_x_mid, sample_map["mid"].x),
                    ("y_mid", plot.expected_y_mid, sample_map["mid"].y),
                    ("x_last", plot.expected_x_last, sample_map["last"].x),
                ]
                for field_label, expected_val, actual_val in checks:
                    if expected_val is not None and abs(actual_val - expected_val) > plot.tolerance:
                        mismatches.append(
                            {
                                "layer": spec.layer_index,
                                "plot": p_idx,
                                "reason": f"{field_label}_mismatch",
                                "expected": expected_val,
                                "actual": actual_val,
                                "tolerance": plot.tolerance,
                            }
                        )
            verified.append(actual)

    if mismatches:
        raise OriginMCPError(
            ErrorCode.DATA_BINDING_MISMATCH,
            f"Data-binding readback failed for {len(mismatches)} plotted dataset(s).",
            details={"graph_name": composed_rec[1], "mismatches": mismatches},
            hint=(
                "Verify workbook short names via `origin_import_table` or `origin_list_project` "
                "(remember `newbook` appends a counter such as `Data1`)."
            ),
        )

    unit = _safe_int(composed_rec[6], 3)
    return ComposeFigureResult(
        short_name=composed_rec[1],
        long_name=composed_rec[2],
        folder=composed_rec[3],
        nlayers=_safe_int(composed_rec[7], len(ordered)),
        width_mm=round(page_units_to_mm(_safe_float(composed_rec[4]), unit), 3),
        height_mm=round(page_units_to_mm(_safe_float(composed_rec[5]), unit), 3),
        verified_bindings=verified,
    )


# ---------------------------------------------------------------------------
# 7. origin_style_layers
# ---------------------------------------------------------------------------


def origin_style_layers(
    client: OriginBridgeClient,
    *,
    graph_name: str,
    layers: Sequence[LayerStyleSpec],
    check_corner_minor_ticks: bool = False,
) -> StyleLayersResult:
    """Apply declarative publication-grade styling across layers."""
    if not layers:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "origin_style_layers requires at least one LayerStyleSpec.",
        )

    lines: list[str] = [f'win -a "{escape_labtalk_string(graph_name)}";']
    corner_checks: list[CornerTickCheckResult] = []
    warnings: list[str] = []

    for spec in layers:
        lines.append(f"layer -s {spec.layer_index};")
        lines.append("layer.unit = 4;")
        lines.append("layer.fixed = 1;")

        if spec.box_thickness_pt is not None:
            th = spec.box_thickness_pt
            lines.append(f"layer.x.thickness = {th:g}; layer.y.thickness = {th:g};")
            if spec.closed_box:
                lines.append(
                    f"layer.x2.show = 1; layer.y2.show = 1; "
                    f"layer.x2.thickness = {th:g}; layer.y2.thickness = {th:g};"
                )

        x_mask = tick_mode_to_bitmask(spec.x_major_ticks, spec.x_minor_tick_dir)
        y_mask = tick_mode_to_bitmask(spec.y_major_ticks, spec.y_minor_tick_dir)
        lines.append(f"layer.x.ticks = {x_mask}; layer.y.ticks = {y_mask};")
        if spec.closed_box:
            lines.append("layer.x2.ticks = 0; layer.y2.ticks = 0;")
            lines.append("layer.x2.showLabels = 0; layer.y2.showLabels = 0;")

        if spec.tick_length_pt is not None:
            tl = spec.tick_length_pt
            lines.append(f"layer.x.tickLength = {tl:g}; layer.y.tickLength = {tl:g};")
        if spec.minor_tick_length_pt is not None:
            mtl = spec.minor_tick_length_pt
            lines.append(f"layer.x.mtickLength = {mtl:g}; layer.y.mtickLength = {mtl:g};")

        if spec.x_from is not None:
            lines.append(f"layer.x.from = {spec.x_from:g};")
        if spec.x_to is not None:
            lines.append(f"layer.x.to = {spec.x_to:g};")
        if spec.y_from is not None:
            lines.append(f"layer.y.from = {spec.y_from:g};")
        if spec.y_to is not None:
            lines.append(f"layer.y.to = {spec.y_to:g};")
        if spec.x_inc is not None:
            lines.append(f"layer.x.inc = {spec.x_inc:g};")
        if spec.y_inc is not None:
            lines.append(f"layer.y.inc = {spec.y_inc:g};")
        if spec.x_minor_ticks is not None:
            lines.append(f"layer.x.minorTicks = {spec.x_minor_ticks};")
        if spec.y_minor_ticks is not None:
            lines.append(f"layer.y.minorTicks = {spec.y_minor_ticks};")

        if spec.x_show_labels is not None:
            lines.append(f"layer.x.showLabels = {1 if spec.x_show_labels else 0};")
        if spec.y_show_labels is not None:
            lines.append(f"layer.y.showLabels = {1 if spec.y_show_labels else 0};")
        if spec.tick_label_pt is not None:
            pt = spec.tick_label_pt
            lines.append(f"layer.x.label.pt = {pt:g}; layer.y.label.pt = {pt:g};")

        for curve in spec.curves:
            lines.append(f"layer.plot = {curve.plot_index};")
            if curve.color_hex is not None:
                lt_col = hex_to_labtalk_color(curve.color_hex)
                lines.append(f"set %C -c {lt_col};")
            if curve.width_pt is not None:
                lt_w = pt_to_curve_width(curve.width_pt)
                lines.append(f"set %C -w {lt_w};")

        if spec.remove_default_titles:
            lines.append("if (exist(xb)) { label -r xb; }")
            lines.append("if (exist(yl)) { label -r yl; }")
            lines.append("if (exist(legend)) { label -r legend; }")

        if check_corner_minor_ticks:
            if (
                spec.x_from is not None
                and spec.x_to is not None
                and spec.x_inc is not None
                and spec.x_minor_ticks is not None
            ):
                chk_x = validate_corner_minor_tick(
                    axis_from=spec.x_from,
                    axis_to=spec.x_to,
                    inc=spec.x_inc,
                    minor_ticks=spec.x_minor_ticks,
                )
                corner_checks.append(chk_x)
                if not chk_x.lands_on_minor_tick:
                    warnings.append(f"Layer {spec.layer_index} X-axis: {chk_x.message}")
            if (
                spec.y_from is not None
                and spec.y_to is not None
                and spec.y_inc is not None
                and spec.y_minor_ticks is not None
            ):
                chk_y = validate_corner_minor_tick(
                    axis_from=spec.y_from,
                    axis_to=spec.y_to,
                    inc=spec.y_inc,
                    minor_ticks=spec.y_minor_ticks,
                )
                corner_checks.append(chk_y)
                if not chk_y.lands_on_minor_tick:
                    warnings.append(f"Layer {spec.layer_index} Y-axis: {chk_y.message}")

    script = "\n".join(lines) + "\n"
    assert_labtalk_safe(script)
    client.run_labtalk(script, capture_log=True)

    return StyleLayersResult(
        graph_name=graph_name,
        styled_layers=[s.layer_index for s in layers],
        corner_tick_checks=corner_checks,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# 8. origin_place_labels (Atomic 3-stage drift-proof label placement)
# ---------------------------------------------------------------------------


def origin_place_labels(
    client: OriginBridgeClient,
    *,
    graph_name: str,
    labels: Sequence[LabelSpec],
    run_pfit2l_first: bool = False,
    pfit2l_margin: PfitMargin = "tight",
    drift_tolerance: float = 1e-3,
) -> PlaceLabelsResult:
    """Place labels with strict multi-round-trip ``pfit2l`` isolation and readback drift guard."""
    if not labels:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "origin_place_labels requires at least one LabelSpec.",
        )

    for lbl in labels:
        sanitize_labtalk_identifier(lbl.name, field_name="label.name")

    round_trips = 0
    width_mm: float | None = None
    height_mm: float | None = None

    # Stage 1: Optional isolated pfit2l round-trip (NEVER combined with label positioning!).
    if run_pfit2l_first:
        pfit_script = build_pfit2l_script(graph_name, margin=pfit2l_margin)
        assert_labtalk_safe(pfit_script)
        pfit_res = client.run_labtalk(pfit_script, capture_log=True)
        round_trips += 1
        for rec in _parse_sentinel_records(str(pfit_res.get("log") or "")):
            if rec and rec[0] == "PFIT2L" and len(rec) >= 5:
                unit = _safe_int(rec[4], 3)
                width_mm = round(page_units_to_mm(_safe_float(rec[2]), unit), 3)
                height_mm = round(page_units_to_mm(_safe_float(rec[3]), unit), 3)

    # Resolve any physical `dy_mm` offsets using each layer's live (y.from, y.to, height_mm).
    needs_geometry = any(lbl.dy_mm is not None for lbl in labels)
    layer_geom: dict[int, tuple[float, float, float]] = {}
    if needs_geometry:
        unique_layers = sorted({lbl.layer_index for lbl in labels if lbl.dy_mm is not None})
        geom_lines = [f'win -a "{escape_labtalk_string(graph_name)}";']
        for li in unique_layers:
            geom_lines.append(f"layer -s {li};")
            geom_lines.append("layer.unit = 4;")
            geom_lines.append(
                f'type "{SENTINEL}|LGEOM|{li}|$(layer.y.from)|$(layer.y.to)|$(layer.height)";'
            )
        geom_script = "\n".join(geom_lines) + "\n"
        assert_labtalk_safe(geom_script)
        geom_res = client.run_labtalk(geom_script, capture_log=True)
        round_trips += 1
        for rec in _parse_sentinel_records(str(geom_res.get("log") or "")):
            if rec and rec[0] == "LGEOM" and len(rec) >= 5:
                layer_geom[_safe_int(rec[1], 1)] = (
                    _safe_float(rec[2]),
                    _safe_float(rec[3]),
                    _safe_float(rec[4]),
                )

    resolved_targets: list[tuple[LabelSpec, float, float]] = []
    for lbl in labels:
        if lbl.y is not None:
            target_y = lbl.y
        else:
            assert lbl.dy_mm is not None
            geom = layer_geom.get(lbl.layer_index)
            if geom is None:
                raise OriginMCPError(
                    ErrorCode.LABTALK_RUNTIME_ERROR,
                    f"Could not read geometry for layer {lbl.layer_index} to resolve dy_mm.",
                    details={"graph_name": graph_name, "layer_index": lbl.layer_index},
                )
            y_from, y_to, h_mm = geom
            target_y = compute_physical_offset_y(
                y_from=y_from,
                y_to=y_to,
                height_mm=h_mm,
                dy_mm=lbl.dy_mm,
                edge=lbl.dy_edge,
            )
        resolved_targets.append((lbl, lbl.x, target_y))

    # Stage 2: Dedicated round-trip with 2-step label creation and NO pfit2l afterwards,
    # followed immediately by Stage 3 coordinate readback.
    place_lines: list[str] = [f'win -a "{escape_labtalk_string(graph_name)}";']
    for lbl, tx, ty in resolved_targets:
        place_lines.append(f"layer -s {lbl.layer_index};")
        place_lines.append(f"if (exist({lbl.name})) {{ label -r {lbl.name}; }}")
        text_esc = lbl.text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "%(CRLF)")
        place_lines.append(f"label -s -n {lbl.name} {text_esc};")
        place_lines.append(
            f"{lbl.name}.attach = {lbl.attach}; "
            f"{lbl.name}.fsize = {lbl.fsize_pt:g}; "
            f"{lbl.name}.rotate = {lbl.rotate_deg:g}; "
            f"{lbl.name}.x = {tx:.6f}; "
            f"{lbl.name}.y = {ty:.6f};"
        )

    # Read back every placed label in its own layer scope.
    for lbl, _, _ in resolved_targets:
        place_lines.append(f"layer -s {lbl.layer_index};")
        place_lines.append(
            f'type "{SENTINEL}|LBLREAD|{lbl.layer_index}|{lbl.name}|'
            f'$({lbl.name}.x)|$({lbl.name}.y)";'
        )

    place_script = "\n".join(place_lines) + "\n"
    assert_labtalk_safe(place_script)
    place_res = client.run_labtalk(place_script, capture_log=True)
    round_trips += 1

    actual_coords: dict[tuple[int, str], tuple[float, float]] = {}
    for rec in _parse_sentinel_records(str(place_res.get("log") or "")):
        if rec and rec[0] == "LBLREAD" and len(rec) >= 5:
            actual_coords[(_safe_int(rec[1], 1), rec[2])] = (
                _safe_float(rec[3]),
                _safe_float(rec[4]),
            )

    verifications: list[PlacedLabelVerification] = []
    drifted: list[dict[str, Any]] = []

    for lbl, tx, ty in resolved_targets:
        actual = actual_coords.get((lbl.layer_index, lbl.name))
        if actual is None:
            drifted.append(
                {
                    "layer_index": lbl.layer_index,
                    "name": lbl.name,
                    "reason": "missing_readback",
                    "target_x": tx,
                    "target_y": ty,
                }
            )
            continue
        ax, ay = actual
        dx = ax - tx
        dy = ay - ty
        ver = PlacedLabelVerification(
            layer_index=lbl.layer_index,
            name=lbl.name,
            target_x=round(tx, 6),
            target_y=round(ty, 6),
            actual_x=round(ax, 6),
            actual_y=round(ay, 6),
            dx=round(dx, 6),
            dy=round(dy, 6),
        )
        verifications.append(ver)
        if abs(dx) > drift_tolerance or abs(dy) > drift_tolerance:
            drifted.append(ver.model_dump(mode="json"))

    if drifted:
        raise OriginMCPError(
            ErrorCode.LABEL_DRIFT_DETECTED,
            (
                f"Label coordinate drift exceeded tolerance ({drift_tolerance}) "
                f"on {len(drifted)} label(s)."
            ),
            details={"graph_name": graph_name, "tolerance": drift_tolerance, "drifted": drifted},
            hint=(
                "Ensure layer dimensions are finalized and `pfit2l` has completed in a prior "
                "round-trip before placing labels."
            ),
        )

    return PlaceLabelsResult(
        graph_name=graph_name,
        pfit2l_executed=run_pfit2l_first,
        round_trips=round_trips,
        width_mm=width_mm,
        height_mm=height_mm,
        labels=verifications,
    )


# ---------------------------------------------------------------------------
# 9. origin_merge_graphs
# ---------------------------------------------------------------------------


def origin_merge_graphs(
    client: OriginBridgeClient,
    *,
    graph_names: Sequence[str],
    folder: str | None = None,
    long_name: str | None = None,
    rows: int = 1,
    cols: int | None = None,
    direction: MergeDirection = "horz",
    keep_sources: bool = True,
    xgap: float = 2.0,
    ygap: float = 2.0,
    left_margin: float = 5.0,
    right_margin: float = 5.0,
    top_margin: float = 5.0,
    bottom_margin: float = 5.0,
) -> MergeGraphsResult:
    """Non-destructively merge multiple graphs with ``+char(10)$+`` delimiter and ``keep:=1``."""
    names = [g.strip() for g in graph_names if g.strip()]
    if len(names) < 2:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "origin_merge_graphs requires at least 2 graph names.",
        )

    n_cols = cols if cols is not None else math.ceil(len(names) / max(1, rows))
    graphs_expr = build_merge_graph_list(names)
    keep_flag = 1 if keep_sources else 0

    lines: list[str] = []
    if folder:
        lines.append(f'pe_cd "{escape_labtalk_string(folder)}";')
    lines.append(
        "merge_graph option:=specified "
        f"graphs:={graphs_expr} "
        f"keep:={keep_flag} arrange:=1 row:={rows} col:={n_cols} dir:={direction} "
        f"xgap:={xgap:g} ygap:={ygap:g} "
        f"leftmg:={left_margin:g} rightmg:={right_margin:g} "
        f"topmg:={top_margin:g} bottommg:={bottom_margin:g} "
        "spaceunit:=percent labeltext:=none linkarrange:=0;"
    )
    if long_name:
        lines.append(f'page.longname$ = "{escape_labtalk_string(long_name)}";')
    lines.append('string __mfp$ = "";')
    lines.append("pe_path page:=page.name$ path:=__mfp$;")
    lines.append(
        f'type "{SENTINEL}|MERGED|%(page.name$)|%(page.longname$)|%(__mfp$)|'
        '$(page.width)|$(page.height)|$(page.unit)|$(page.nlayers)";'
    )

    script = "\n".join(lines) + "\n"
    assert_labtalk_safe(script)
    res = client.run_labtalk(script, capture_log=True)
    records = _parse_sentinel_records(str(res.get("log") or ""))

    merged_rec = next((r for r in records if r and r[0] == "MERGED" and len(r) >= 8), None)
    if merged_rec is None:
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            "merge_graph did not return a MERGED confirmation.",
            details={"source_graphs": names, "log": res.get("log", "")},
        )

    unit = _safe_int(merged_rec[6], 3)
    return MergeGraphsResult(
        short_name=merged_rec[1],
        long_name=merged_rec[2],
        folder=merged_rec[3],
        source_graphs=names,
        keep_sources=keep_sources,
        nlayers=_safe_int(merged_rec[7], len(names)),
        width_mm=round(page_units_to_mm(_safe_float(merged_rec[4]), unit), 3),
        height_mm=round(page_units_to_mm(_safe_float(merged_rec[5]), unit), 3),
    )


# ---------------------------------------------------------------------------
# 10. origin_render_preview
# ---------------------------------------------------------------------------


def origin_render_preview(
    client: OriginBridgeClient,
    *,
    graph_name: str,
    output_path: str | None = None,
    max_width_px: int = 1600,
    staging_root: Path | None = None,
) -> RenderPreviewResult:
    """Activate graph, export PNG preview to a WSL-accessible path, and return dimensions."""
    if max_width_px <= 0:
        raise OriginMCPError(ErrorCode.INVALID_REQUEST, "max_width_px must be > 0.")

    if output_path is not None:
        dest_path = (
            windows_to_wsl_path(output_path) if is_windows_path(output_path) else Path(output_path)
        )
    else:
        preview_dir = Path(tempfile.gettempdir()) / "origin-mcp-previews"
        preview_dir.mkdir(parents=True, exist_ok=True)
        dest_path = preview_dir / f"{graph_name}_{uuid.uuid4().hex[:8]}.png"

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    stem = f"preview_{uuid.uuid4().hex[:8]}"

    with stage_output_dir(staging_root=staging_root) as staged_dir:
        script = build_export_graph_script(
            graph_name=graph_name,
            windows_dir=staged_dir.windows_path,
            filename_stem=stem,
            fmt="png",
            width_px=max_width_px,
        )
        assert_labtalk_safe(script)
        res = client.run_labtalk(script, capture_log=True)

        exported_file = staged_dir.wsl_path / f"{stem}.png"
        if not exported_file.is_file():
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                f"Origin did not write preview PNG at expected path: {exported_file}",
                details={"graph_name": graph_name, "staged_path": str(exported_file)},
            )
        shutil.copy2(exported_file, dest_path)

    pixel_w, pixel_h = read_png_dimensions(dest_path)
    width_mm, height_mm = _extract_export_dimensions(str(res.get("log") or ""))

    return RenderPreviewResult(
        graph_name=graph_name,
        image_path=str(dest_path),
        width_mm=width_mm,
        height_mm=height_mm,
        width_cm=round(width_mm / 10.0, 3),
        height_cm=round(height_mm / 10.0, 3),
        pixel_width=pixel_w,
        pixel_height=pixel_h,
    )


# ---------------------------------------------------------------------------
# 11. origin_export_figure
# ---------------------------------------------------------------------------


def origin_export_figure(
    client: OriginBridgeClient,
    *,
    graph_name: str,
    output_path: str,
    fmt: ExportFormat = "png",
    dpi: int = 600,
    width_px: int | None = None,
    staging_root: Path | None = None,
) -> ExportFigureResult:
    """Export final publication figure (default PNG-only; PDF only when explicitly requested)."""
    if dpi <= 0:
        raise OriginMCPError(ErrorCode.INVALID_REQUEST, "dpi must be positive.")

    dest_path = (
        windows_to_wsl_path(output_path) if is_windows_path(output_path) else Path(output_path)
    )
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    # Read physical page width first so PNG export hits exact physical DPI pixel dimensions.
    dim_script = (
        f'win -a "{escape_labtalk_string(graph_name)}";\n'
        f'type "{SENTINEL}|EXPORT|%(page.name$)|$(page.width)|$(page.height)|$(page.unit)";\n'
    )
    dim_res = client.run_labtalk(dim_script, capture_log=True)
    width_mm, height_mm = _extract_export_dimensions(str(dim_res.get("log") or ""))

    computed_width_px = width_px
    if fmt == "png" and computed_width_px is None and width_mm > 0:
        computed_width_px = max(1, round(width_mm / 25.4 * dpi))

    stem = f"export_{uuid.uuid4().hex[:8]}"
    with stage_output_dir(staging_root=staging_root) as staged_dir:
        script = build_export_graph_script(
            graph_name=graph_name,
            windows_dir=staged_dir.windows_path,
            filename_stem=stem,
            fmt=fmt,
            width_px=computed_width_px if fmt == "png" else None,
            dpi=dpi if fmt == "png" else None,
        )
        assert_labtalk_safe(script)
        exp_res = client.run_labtalk(script, capture_log=True)

        exported_file = staged_dir.wsl_path / f"{stem}.{fmt}"
        if not exported_file.is_file():
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                f"Origin did not write exported {fmt.upper()} file at: {exported_file}",
                details={"graph_name": graph_name, "staged_path": str(exported_file)},
            )
        shutil.copy2(exported_file, dest_path)

    exp_w_mm, exp_h_mm = _extract_export_dimensions(str(exp_res.get("log") or ""))
    if exp_w_mm > 0 and exp_h_mm > 0:
        width_mm, height_mm = exp_w_mm, exp_h_mm

    pixel_w: int | None = None
    pixel_h: int | None = None
    if fmt == "png":
        pixel_w, pixel_h = read_png_dimensions(dest_path)

    return ExportFigureResult(
        graph_name=graph_name,
        output_path=str(dest_path),
        format=fmt,
        dpi=dpi,
        width_mm=width_mm,
        height_mm=height_mm,
        pixel_width=pixel_w,
        pixel_height=pixel_h,
    )


def _extract_export_dimensions(log_text: str) -> tuple[float, float]:
    for rec in _parse_sentinel_records(log_text):
        if rec and rec[0] == "EXPORT" and len(rec) >= 5:
            unit = _safe_int(rec[4], 3)
            w_mm = round(page_units_to_mm(_safe_float(rec[2]), unit), 3)
            h_mm = round(page_units_to_mm(_safe_float(rec[3]), unit), 3)
            return w_mm, h_mm
    return 0.0, 0.0


# ---------------------------------------------------------------------------
# 12. origin_run_labtalk
# ---------------------------------------------------------------------------


def origin_run_labtalk(
    client: OriginBridgeClient,
    *,
    script: str,
    capture_log: bool = True,
    allow_unsafe: bool = False,
    timeout_s: float = 30.0,
) -> RunLabTalkResult:
    """Escape hatch to run LabTalk with pre-flight static syntax guard and UI-block detection."""
    if not allow_unsafe:
        assert_labtalk_safe(script)

    res = client.run_labtalk(script, capture_log=capture_log, timeout=timeout_s)
    return RunLabTalkResult(
        ok=bool(res.get("ok", True)),
        log=str(res.get("log") or ""),
        elapsed_ms=float(res.get("elapsed_ms", 0.0)),
        active_window=str(res.get("active_window") or ""),
        static_guard_bypassed=allow_unsafe,
    )
