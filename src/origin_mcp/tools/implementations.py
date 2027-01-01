"""Deterministic implementations for all 12 Origin MCP tools."""

from __future__ import annotations

import contextlib
import itertools
import math
import re
import shutil
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from origin_mcp.bridge_client import (
    DiscoveredInstance,
    DiscoveryReport,
    OriginBridgeClient,
    build_no_live_instances_error,
    extract_project_name,
    match_target,
)
from origin_mcp.labtalk import (
    FIELD_SEP,
    PLOT_TYPE_IDS,
    POLAR_BAR_TEMPLATE,
    POLAR_PLOT_KINDS,
    SENTINEL,
    UNIVARIATE_PLOT_KINDS,
    CornerTickCheckResult,
    assert_labtalk_safe,
    build_activate_window_lines,
    build_curve_style_lines,
    build_ensure_folder_lines,
    build_export_graph_script,
    build_import_table_script,
    build_inspect_graph_script,
    build_list_project_script,
    build_merge_graph_list,
    build_pfit2l_script,
    build_plot_command,
    column_index_to_letter,
    column_letter_to_index,
    compute_physical_offset_y,
    curve_width_to_pt,
    escape_labtalk_string,
    normalize_template_name,
    origin_color_to_hex,
    page_units_to_mm,
    sanitize_labtalk_identifier,
    sanitize_template_name,
    tick_mode_to_bitmask,
    validate_corner_minor_tick,
)
from origin_mcp.paths import (
    _safe_filename,
    default_preview_dir,
    is_windows,
    is_windows_path,
    read_png_dimensions,
    stage_file_for_origin,
    stage_output_dir,
    to_local_path,
)
from origin_mcp.protocol import ErrorCode, OriginMCPError
from origin_mcp.tools.models import (
    BoundingBox,
    ColormapInfo,
    ColumnDesignation,
    ColumnEndpointSample,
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
    LayerScaleInfo,
    LayerStyleSpec,
    MatrixSample,
    MergeDirection,
    MergeGraphsResult,
    OriginInstanceSummary,
    PfitMargin,
    PlacedLabelVerification,
    PlaceLabelsResult,
    PlotKind,
    PlotStyleInfo,
    PlottedDatasetInfo,
    PolarAxisSpec,
    ProjectListing,
    ReferenceCircleInfo,
    RenderPreviewResult,
    RowRangeSpec,
    RunLabTalkResult,
    SampledPoint,
    StatusResult,
    StyleLayersResult,
    TailPolicy,
    VirtualMatrixSourceInfo,
    WorkbookSummary,
    WriteColumnSpec,
)

# OriginLab `wks.col.type` integer codes (verified against Origin 2027).
_DESIGNATION_CODE: dict[ColumnDesignation, int] = {
    "Y": 1,
    "Disregard": 2,
    "YErr": 3,
    "X": 4,
    "Label": 5,
    "Z": 6,
    "XErr": 7,
}
_CODE_DESIGNATION = {v: k for k, v in _DESIGNATION_CODE.items()}

_PREVIEW_MAX_FILES = 50

_TEMPLATE_PLOT_KINDS: dict[str, PlotKind] = {
    "origin": "line",
    "line": "line",
    "scatter": "scatter",
    "linesymb": "line_symbol",
    "column": "column",
    "bar": "bar",
    "area": "area",
    "hist": "histogram",
    "box": "box",
    "polarthetarbar": "polar_bar",
}
_KIND_TEMPLATES: dict[PlotKind, str] = {
    "line": "line",
    "scatter": "scatter",
    "line_symbol": "linesymb",
    "column": "column",
    "bar": "bar",
    "area": "area",
    "histogram": "origin",
    "box": "origin",
    "polar_bar": POLAR_BAR_TEMPLATE,
}
# PolarThetaRBar is template-driven (plot:=230), so Origin's `get %C -pt` readback
# may report either the template ID (230) or the resolved bar/column ID (203).
_EXPECTED_NATIVE_PLOT_IDS: dict[PlotKind, frozenset[int]] = {
    kind: (frozenset({203, 230}) if kind == "polar_bar" else frozenset({pid}))
    for kind, pid in PLOT_TYPE_IDS.items()
}


def _parse_sentinel_records(log_text: str) -> list[list[str]]:
    """Extract all ``__OMCP__<|OMCP|>...`` structured records from captured LabTalk output.

    Skips raw payload lines inside ``LABELTEXT_BEGIN``..``LABELTEXT_END`` blocks so literal
    sentinel text inside a graph label cannot spoof a record.
    """
    records: list[list[str]] = []
    prefix = f"{SENTINEL}{FIELD_SEP}"
    begin_prefix = f"{prefix}LABELTEXT_BEGIN{FIELD_SEP}"
    end_prefix = f"{prefix}LABELTEXT_END{FIELD_SEP}"
    in_label_text: tuple[int, str] | None = None
    for raw_line in log_text.splitlines():
        line = raw_line.strip(" \t\r\n")
        if in_label_text is not None:
            if line.startswith(end_prefix):
                parts = line.split(FIELD_SEP)
                if len(parts) >= 4 and (_record_int(parts[2]), parts[3]) == in_label_text:
                    in_label_text = None
                    records.append(parts[1:])
            continue
        idx = line.find(prefix)
        if idx < 0:
            continue
        sliced = line[idx:]
        parts = sliced.split(FIELD_SEP)
        if sliced.startswith(begin_prefix) and len(parts) >= 4:
            li = _record_int(parts[2])
            if li is not None and li >= 1:
                in_label_text = (li, parts[3])
        records.append(parts[1:])
    return records


def _run_and_check(
    client: OriginBridgeClient,
    script: str,
    *,
    capture_log: bool = True,
    read_only: bool = False,
    timeout: float | None = None,
    operation: str = "LabTalk execution",
) -> dict[str, Any]:
    """Run LabTalk and raise ``LABTALK_RUNTIME_ERROR`` whenever Origin returns ``ok=False``."""
    res = client.run_labtalk(
        script,
        capture_log=capture_log,
        read_only=read_only,
        timeout=timeout,
    )
    if not res.get("ok", False):
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            f"{operation} failed in Origin (lt_exec returned False).",
            details={"log": str(res.get("log") or ""), "active_window": res.get("active_window")},
        )
    return res


def _assert_active_window_matches(
    actual_name: str,
    expected_name: str,
    *,
    kind: str = "graph",
) -> None:
    if not actual_name or actual_name.strip().lower() != expected_name.strip().lower():
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            (
                f"Target {kind} '{expected_name}' could not be activated "
                f"(Origin active page is '{actual_name}')."
            ),
            details={"expected": expected_name, "actual": actual_name, "kind": kind},
            hint=f"Verify the {kind} short name via `origin_list_project`.",
        )


def _safe_page_units_to_mm(value: float, unit: int) -> float:
    try:
        return page_units_to_mm(value, unit)
    except ValueError as exc:
        raise OriginMCPError(ErrorCode.INVALID_REQUEST, str(exc)) from exc


def _safe_float(value: str, default: float = 0.0) -> float:
    try:
        parsed = float(value)
        return default if math.isnan(parsed) else parsed
    except (ValueError, TypeError):
        return default


def _optional_float(value: str) -> float | None:
    """No synthetic zero for missing/invalid Origin samples."""
    try:
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (ValueError, TypeError):
        return None


def _safe_int(value: str, default: int = 0) -> int:
    try:
        return round(float(value))
    except (ValueError, TypeError):
        return default


# Quoted worksheet names may themselves contain ! (or escaped quotes).
_RANGE_REF = re.compile(r"""^\[([^\]]+)\](?:"(?:[^"]|"")*"|'(?:[^']|'')*'|[^!"']*)!(.*)$""")


def _split_dataset_ref(dataset_name: str) -> tuple[str, str]:
    """Return confirmed workbook and column identities; retain raw ranges separately."""
    cleaned = dataset_name.strip()
    match = _RANGE_REF.fullmatch(cleaned)
    if match:
        book, tail = match.groups()
        if book == "??":
            return "", ""
        column = re.match(r'([A-Za-z_][A-Za-z0-9_]*)(?=["\[\s]|$)', tail)
        return book, column.group(1).upper() if column else ""
    if cleaned.startswith("["):
        # A malformed range can still have a confirmed workbook prefix.
        prefix = re.match(r"^\[([^\]]+)\]", cleaned)
        return (prefix.group(1) if prefix and prefix.group(1) != "??" else "", "")
    if "_" in cleaned:
        book, col = cleaned.rsplit("_", 1)
        return book, col
    return cleaned, ""


def _canonical_dataset_ref(raw: str) -> str:
    book, col = _split_dataset_ref(raw)
    return f"{book}_{col}" if col else raw


def _record_int(value: str) -> int | None:
    number = _optional_float(value)
    return int(number) if number is not None and number.is_integer() else None


def _parse_xy_plot_record(rec: list[str], *, xyz: bool = False) -> PlottedDatasetInfo:
    """Read only available fields; never synthesize zero from missing capture."""
    if len(rec) < 3 or rec[0] not in ("PLOT", "BIND"):
        raise ValueError("Invalid XY plot record")
    li, pi = (_record_int(val) for val in rec[1:3])
    if li is None or pi is None or li < 1 or pi < 1:
        raise ValueError("Invalid plot indices")

    def field(idx: int) -> str:
        return rec[idx] if idx < len(rec) else ""

    x_raw, y_raw = field(3), field(4)
    n_pts = _record_int(field(5))
    native = _record_int(field(12))
    book, y_col = _split_dataset_ref(y_raw)
    _, x_col = _split_dataset_ref(x_raw)
    samples: list[SampledPoint] = []
    positions: tuple[Literal["first", "mid", "last"], ...] = ("first", "mid", "last")
    if n_pts is not None and n_pts > 0:
        for idx, (pos, row) in enumerate(zip(positions, (1, (n_pts + 1) // 2, n_pts), strict=True)):
            samples.append(
                SampledPoint(
                    position=pos,
                    row=row,
                    x=_optional_float(field(6 + 2 * idx)),
                    y=_optional_float(field(7 + 2 * idx)),
                    z=_optional_float(field(14 + idx)) if xyz else None,
                )
            )
    return PlottedDatasetInfo(
        layer_index=li,
        plot_index=pi,
        x_dataset=_canonical_dataset_ref(x_raw),
        y_dataset=_canonical_dataset_ref(y_raw),
        book_short_name=book,
        x_col=x_col,
        y_col=y_col,
        n_points=n_pts if n_pts is not None and n_pts >= 0 else 0,
        x_range=x_raw or None,
        y_range=y_raw or None,
        native_plot_type=native,
        data_kind="xyz" if xyz else "xy",
        z_range=field(13) or None if xyz else None,
        samples=samples,
        sample_readback_complete=(
            len(rec) == (17 if xyz else 13)
            and n_pts is not None
            and n_pts >= 0
            and native is not None
            and bool(x_col and y_col)
            and (not xyz or bool(_split_dataset_ref(field(13))[1]))
        ),
    )


def _parse_y_plot_record(rec: list[str]) -> PlottedDatasetInfo:
    if len(rec) < 3 or rec[0] not in ("PLOTY", "BINDY"):
        raise ValueError("Invalid Y-only plot record")
    li, pi = (_record_int(val) for val in rec[1:3])
    if li is None or pi is None or li < 1 or pi < 1:
        raise ValueError("Invalid plot indices")

    def field(idx: int) -> str:
        return rec[idx] if idx < len(rec) else ""

    raw = field(3)
    count = _record_int(field(4))
    native = _record_int(field(8))
    book, col = _split_dataset_ref(raw)
    positions: tuple[Literal["first", "mid", "last"], ...] = ("first", "mid", "last")
    samples = (
        [
            SampledPoint(position=pos, row=row, x=None, y=_optional_float(field(5 + i)))
            for i, (pos, row) in enumerate(
                zip(positions, (1, (count + 1) // 2, count), strict=True)
            )
        ]
        if count is not None and count > 0
        else []
    )
    return PlottedDatasetInfo(
        layer_index=li,
        plot_index=pi,
        x_dataset="",
        y_dataset=_canonical_dataset_ref(raw),
        book_short_name=book,
        x_col="",
        y_col=col,
        n_points=count if count is not None and count >= 0 else 0,
        native_plot_type=native,
        y_range=raw or None,
        data_kind="y",
        samples=samples,
        sample_readback_complete=len(rec) == 9
        and count is not None
        and count >= 0
        and native is not None
        and bool(col),
    )


def _resolve_col_letter(col_spec: int | str) -> tuple[int, str]:
    try:
        if isinstance(col_spec, int):
            return col_spec, column_index_to_letter(col_spec)
        cleaned = col_spec.strip()
        if cleaned.isdigit():
            idx = int(cleaned)
            return idx, column_index_to_letter(idx)
        idx = column_letter_to_index(cleaned)
        return idx, cleaned.upper()
    except ValueError as exc:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            str(exc),
            details={"column": col_spec},
        ) from exc


def _prune_preview_dir(preview_dir: Path, *, max_files: int = _PREVIEW_MAX_FILES) -> None:
    """Keep default preview cache bounded by removing oldest PNGs beyond *max_files*."""
    with contextlib.suppress(OSError):
        pngs = sorted(
            preview_dir.glob("*.png"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for stale in pngs[max_files:]:
            with contextlib.suppress(OSError):
                stale.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 1. origin_status
# ---------------------------------------------------------------------------


def _instance_to_summary(
    inst: DiscoveredInstance,
    *,
    is_selected: bool = False,
) -> OriginInstanceSummary:
    return OriginInstanceSummary(
        instance_id=inst.instance_id,
        pid=inst.pid,
        port=inst.port,
        host=inst.host,
        origin_version=inst.origin_version,
        bridge_version=inst.bridge_version,
        project_path=inst.project_path,
        project_name=inst.project_name,
        active_window=inst.active_window,
        active_folder=inst.active_folder,
        visible=inst.visible,
        ui_healthy=not inst.heartbeat.ui_blocked,
        ui_blocked=inst.heartbeat.ui_blocked,
        modal_dialog_title=inst.heartbeat.modal_dialog_title,
        queue_depth=inst.heartbeat.queue_depth,
        uptime_s=inst.heartbeat.uptime_s,
        is_selected=is_selected,
        handshake_path=str(inst.handshake_path),
    )


def _status_from_instance(
    inst: DiscoveredInstance,
    *,
    all_instances: Sequence[OriginInstanceSummary],
    selected_target: str | None,
    selection_required: bool = False,
) -> StatusResult:
    return StatusResult(
        connected=True,
        stopped=False,
        instance_id=inst.instance_id,
        origin_version=inst.origin_version,
        project_path=inst.project_path,
        project_name=inst.project_name,
        active_window=inst.active_window,
        active_folder=inst.active_folder,
        visible=inst.visible,
        ui_healthy=not inst.heartbeat.ui_blocked,
        ui_blocked=inst.heartbeat.ui_blocked,
        modal_dialog_title=inst.heartbeat.modal_dialog_title,
        queue_depth=inst.heartbeat.queue_depth,
        uptime_s=inst.heartbeat.uptime_s,
        host=inst.host,
        port=inst.port,
        pid=inst.pid,
        handshake_path=str(inst.handshake_path),
        instance_count=len(all_instances),
        selected_target=selected_target,
        selection_required=selection_required,
        instances=list(all_instances),
    )


def origin_status(
    client: OriginBridgeClient,
    *,
    target: str | None = None,
    select: bool = False,
    clear_selection: bool = False,
    timeout_s: float = 5.0,
) -> StatusResult:
    """Check bridge connectivity, inspect all live Origin instances, or select a session target."""
    if select and clear_selection:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "Cannot set both select=True and clear_selection=True in the same call.",
        )
    if clear_selection:
        client.clear_selection()

    # Fast single-file path when explicitly pinned (--handshake / ORIGIN_MCP_BRIDGE_HANDSHAKE)
    # and no explicit target selector was requested.
    if client.is_pinned_single_file and target is None:
        handshake = client.load_handshake()
        hb = client.heartbeat(timeout=min(timeout_s, 2.0))
        inst_id = f"pid:{hb.pid}"

        if hb.ui_blocked:
            raise OriginMCPError(
                ErrorCode.ORIGIN_UI_BLOCKED,
                (
                    "Origin's UI thread is currently blocked by a modal dialog"
                    + (f": {hb.modal_dialog_title!r}" if hb.modal_dialog_title else ".")
                ),
                details={"heartbeat": hb.model_dump(mode="json")},
                hint="Dismiss the modal dialog inside Origin, then retry.",
            )

        st = client.status(timeout=timeout_s)
        proj_path = str(st.get("project_path") or "")
        proj_name = extract_project_name(proj_path, window_title=hb.window_title)
        version = str(st.get("origin_version") or hb.origin_version)
        active_win = str(st.get("active_window") or "")
        active_folder = str(st.get("active_folder") or "")
        visible = bool(st.get("visible", True))
        summary = OriginInstanceSummary(
            instance_id=inst_id,
            pid=hb.pid,
            port=handshake.port,
            host=handshake.host,
            origin_version=version,
            bridge_version=hb.bridge_version,
            project_path=proj_path,
            project_name=proj_name,
            active_window=active_win,
            active_folder=active_folder,
            visible=visible,
            ui_healthy=not hb.ui_blocked,
            ui_blocked=hb.ui_blocked,
            modal_dialog_title=hb.modal_dialog_title,
            queue_depth=hb.queue_depth,
            uptime_s=hb.uptime_s,
            is_selected=False,
            handshake_path=str(client.handshake_path),
        )
        return StatusResult(
            connected=True,
            stopped=False,
            instance_id=inst_id,
            origin_version=version,
            project_path=proj_path,
            project_name=proj_name,
            active_window=active_win,
            active_folder=active_folder,
            visible=visible,
            ui_healthy=not hb.ui_blocked,
            ui_blocked=hb.ui_blocked,
            modal_dialog_title=hb.modal_dialog_title,
            queue_depth=hb.queue_depth,
            uptime_s=hb.uptime_s,
            host=handshake.host,
            port=handshake.port,
            pid=hb.pid,
            handshake_path=str(client.handshake_path),
            instance_count=1,
            selected_target=client.selected_target,
            selection_required=False,
            instances=[summary],
        )

    # Multi-instance discovery (or explicit target selector)
    report = client.discover_instances(
        include_status=True,
        prune_stale=not client.is_pinned_single_file,
        status_timeout_s=min(timeout_s, 2.0),
    )
    if not report.instances:
        raise build_no_live_instances_error(
            client,
            report,
            hint=(
                "Open Origin using the registered User Files Folder, "
                "or check the installation with origin-mcp doctor."
            )
            if not report.unreachable_files
            else None,
        )

    # Read-only status / instance listing / sticky target selection
    if target is not None:
        matched = match_target(report.instances, target)
        if matched.heartbeat.ui_blocked:
            summaries = [
                _instance_to_summary(inst, is_selected=client.is_selected(inst))
                for inst in report.instances
            ]
            raise OriginMCPError(
                ErrorCode.ORIGIN_UI_BLOCKED,
                (
                    f"Origin instance '{matched.instance_id}' ({matched.project_name}) UI thread "
                    "is currently blocked by a modal dialog"
                    + (
                        f": {matched.heartbeat.modal_dialog_title!r}"
                        if matched.heartbeat.modal_dialog_title
                        else "."
                    )
                ),
                details={
                    "instance_id": matched.instance_id,
                    "pid": matched.pid,
                    "project_name": matched.project_name,
                    "heartbeat": matched.heartbeat.model_dump(mode="json"),
                    "instances": [s.model_dump(mode="json") for s in summaries],
                },
                hint="Dismiss the modal dialog inside Origin, then retry.",
            )
        if select:
            client.select_instance(matched)
        summaries = [
            _instance_to_summary(inst, is_selected=client.is_selected(inst))
            for inst in report.instances
        ]
        return _status_from_instance(
            matched,
            all_instances=summaries,
            selected_target=client.selected_target,
            selection_required=False,
        )

    return status_from_discovery(client, report, select=select)


def status_from_discovery(
    client: OriginBridgeClient,
    report: DiscoveryReport,
    *,
    select: bool = False,
) -> StatusResult:
    """Build a ``StatusResult`` from an existing ``DiscoveryReport`` (no extra RPCs)."""
    selected, _stale_cleared = client.resolve_selected(report.instances)

    if len(report.instances) == 1:
        only = report.instances[0]
        if only.heartbeat.ui_blocked:
            summaries = [_instance_to_summary(only, is_selected=client.is_selected(only))]
            raise OriginMCPError(
                ErrorCode.ORIGIN_UI_BLOCKED,
                (
                    "Origin's UI thread is currently blocked by a modal dialog"
                    + (
                        f": {only.heartbeat.modal_dialog_title!r}"
                        if only.heartbeat.modal_dialog_title
                        else "."
                    )
                ),
                details={
                    "instance_id": only.instance_id,
                    "heartbeat": only.heartbeat.model_dump(mode="json"),
                    "instances": [s.model_dump(mode="json") for s in summaries],
                },
                hint="Dismiss the modal dialog inside Origin, then retry.",
            )
        if select:
            client.select_instance(only)
        summaries = [_instance_to_summary(only, is_selected=client.is_selected(only))]
        return _status_from_instance(
            only,
            all_instances=summaries,
            selected_target=client.selected_target,
            selection_required=False,
        )

    # 2+ live instances and target is omitted
    if select:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "select=True requires an explicit target when multiple Origin instances are running.",
            details={
                "instances": [inst.to_brief_dict() for inst in report.instances],
            },
            hint="Call origin_status(target='<project_name|pid:N>', select=True).",
        )

    summaries = [
        _instance_to_summary(inst, is_selected=client.is_selected(inst))
        for inst in report.instances
    ]
    if selected is not None:
        return _status_from_instance(
            selected,
            all_instances=summaries,
            selected_target=selected.instance_id,
            selection_required=False,
        )

    return StatusResult(
        connected=True,
        stopped=False,
        ui_healthy=any(not inst.heartbeat.ui_blocked for inst in report.instances),
        ui_blocked=all(inst.heartbeat.ui_blocked for inst in report.instances),
        instance_count=len(summaries),
        selected_target=None,
        selection_required=True,
        instances=summaries,
    )


# ---------------------------------------------------------------------------
# 2. origin_list_project
# ---------------------------------------------------------------------------


def origin_list_project(
    client: OriginBridgeClient,
    *,
    target: str | None = None,
) -> ProjectListing:
    """List all graphs and workbooks in the active Origin project with exact PE folder paths."""
    bound = client.for_target(target)
    # Read both page collections separately in bounded pages. A capped capture
    # used to silently omit the tail of large projects; require the end marker
    # and exact row count for every page, retry smaller pages if needed.
    records: list[list[str]] = []
    totals: dict[str, int] = {}
    for kind in ("GRAPH", "BOOK"):
        offset, limit = 0, 12
        names: set[str] = set()
        while True:
            script = build_list_project_script(kind, offset=offset, limit=limit)
            res = _run_and_check(
                bound, script, capture_log=True, read_only=True, operation="origin_list_project"
            )
            page = _parse_sentinel_records(str(res.get("log") or ""))
            end = next((r for r in page if len(r) >= 3 and r[:2] == ["LIST_END", kind]), None)
            total = _safe_int(end[2], -1) if end else -1
            entries = [
                r for r in page if r and r[0] == kind and len(r) >= (8 if kind == "GRAPH" else 6)
            ]
            expected = min(limit, max(0, total - offset))
            if end is None or total < 0 or len(entries) != expected:
                if limit > 1:
                    limit = max(1, limit // 2)
                    continue
                raise OriginMCPError(
                    ErrorCode.LABTALK_RUNTIME_ERROR,
                    "Project listing capture incomplete; refusing to return a "
                    "partial list as complete.",
                    details={
                        "kind": kind,
                        "offset": offset,
                        "received": len(entries),
                        "total": total,
                    },
                    hint="Try again when project contents and Origin's output capture are stable.",
                )
            if (kind in totals and totals[kind] != total) or any(r[1] in names for r in entries):
                raise OriginMCPError(
                    ErrorCode.LABTALK_RUNTIME_ERROR,
                    "Project changed during paged listing; retry.",
                    details={"kind": kind, "offset": offset},
                )
            totals[kind] = total
            names.update(r[1] for r in entries)
            records.extend(entries)
            offset += len(entries)
            if offset >= total:
                break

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
                    width_mm=round(_safe_page_units_to_mm(w_raw, unit), 3),
                    height_mm=round(_safe_page_units_to_mm(h_raw, unit), 3),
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

    return ProjectListing(
        graphs=graphs,
        workbooks=workbooks,
        graph_count=len(graphs),
        workbook_count=len(workbooks),
        complete=True,
    )


# ---------------------------------------------------------------------------
# 3. origin_inspect_graph
# ---------------------------------------------------------------------------


_RANGE_BOOK_SHEET_RE = re.compile(
    r"""^\[([^\]]+)\](?:"((?:[^"]|"")*)"|'((?:[^']|'')*)'|([^!"']*))!(.*)$"""
)
_LABEL_BOUNDS_TOL_MM = 0.5


def _parse_label_texts(log_text: str) -> dict[tuple[int, str], str]:
    """Extract multiline ``LABELTEXT_BEGIN``..``LABELTEXT_END`` blocks keyed by (layer, name)."""
    begin_prefix = f"{SENTINEL}{FIELD_SEP}LABELTEXT_BEGIN{FIELD_SEP}"
    end_prefix = f"{SENTINEL}{FIELD_SEP}LABELTEXT_END{FIELD_SEP}"
    texts: dict[tuple[int, str], str] = {}
    active_key: tuple[int, str] | None = None
    buf: list[str] = []
    for raw_line in log_text.splitlines():
        stripped = raw_line.strip(" \t\r\n")
        if stripped.startswith(begin_prefix):
            parts = stripped.split(FIELD_SEP)
            if len(parts) >= 4:
                li = _record_int(parts[2])
                if li is not None and li >= 1:
                    active_key = (li, parts[3])
                    buf = []
                    continue
        if stripped.startswith(end_prefix) and active_key is not None:
            parts = stripped.split(FIELD_SEP)
            if len(parts) >= 4 and (_record_int(parts[2]), parts[3]) == active_key:
                texts[active_key] = "\n".join(buf)
                active_key = None
                buf = []
                continue
        if active_key is not None:
            buf.append(raw_line.rstrip("\r"))
    return texts


def _split_range_book_sheet(raw: str) -> tuple[str | None, str | None]:
    """Return ``(book_short_name, sheet_name)`` when *raw* names a real backing workbook."""
    cleaned = raw.strip()
    match = _RANGE_BOOK_SHEET_RE.fullmatch(cleaned)
    if match is None:
        return None, None
    book = match.group(1).strip()
    if not book or book == "??":
        return None, None
    if match.group(2) is not None:
        sheet = match.group(2).replace('""', '"')
    elif match.group(3) is not None:
        sheet = match.group(3).replace("''", "'")
    else:
        sheet = match.group(4) or ""
    return book, sheet.strip() or None


def _parse_plot_style_record(
    records: list[list[str]], layer_index: int, plot_index: int
) -> PlotStyleInfo | None:
    """Extract optional ``PLOTSTYLE`` record matching ``(layer_index, plot_index)``."""
    rec = next(
        (
            r
            for r in records
            if len(r) >= 8
            and r[0] == "PLOTSTYLE"
            and (_record_int(r[1]), _record_int(r[2])) == (layer_index, plot_index)
        ),
        None,
    )
    if rec is None:
        return None
    color_raw = _record_int(rec[3])
    width_raw = _record_int(rec[4])
    return PlotStyleInfo(
        color_raw=color_raw,
        color_hex=origin_color_to_hex(color_raw) if color_raw is not None else None,
        line_width_pt=round(curve_width_to_pt(width_raw), 4)
        if width_raw is not None and width_raw > 0
        else None,
        line_style=_record_int(rec[5]),
        symbol_shape=_record_int(rec[6]),
        # Raw `get __dp -z` value (units not confirmed as pt on OriginPro 2027).
        symbol_size_pt=_optional_float(rec[7]),
    )


def _check_label_bounds(
    labels: list[GraphLabelInfo],
    layers: list[LayerInfo],
    *,
    page_width_mm: float,
    page_height_mm: float,
) -> list[str]:
    """Flag labels clipping past the page boundary (and Legends extending outside their layer)."""
    layer_by_idx = {ly.layer_index: ly for ly in layers}
    clip_warnings: list[str] = []
    tol = _LABEL_BOUNDS_TOL_MM
    for lbl in labels:
        bbox = lbl.bbox
        if bbox is None or any(v is None for v in (bbox.left, bbox.top, bbox.width, bbox.height)):
            continue
        assert bbox.left is not None and bbox.top is not None
        assert bbox.width is not None and bbox.height is not None
        right = bbox.left + bbox.width
        bottom = bbox.top + bbox.height
        if (
            bbox.left < -tol
            or bbox.top < -tol
            or right > page_width_mm + tol
            or bottom > page_height_mm + tol
        ):
            lbl.out_of_bounds = True
            lbl.bounds_reason = "outside_page"
            clip_warnings.append(
                f"Layer {lbl.layer_index} label '{lbl.name}': bounding box clips outside page "
                f"({bbox.left:.1f},{bbox.top:.1f},{right:.1f},{bottom:.1f} mm vs "
                f"{page_width_mm:.1f}x{page_height_mm:.1f} mm)."
            )
            continue
        if lbl.name.lower() == "legend":
            ly = layer_by_idx.get(lbl.layer_index)
            if ly is not None:
                l_right = ly.left_mm + ly.width_mm
                l_bottom = ly.top_mm + ly.height_mm
                if (
                    bbox.left < ly.left_mm - tol
                    or bbox.top < ly.top_mm - tol
                    or right > l_right + tol
                    or bottom > l_bottom + tol
                ):
                    lbl.out_of_bounds = True
                    lbl.bounds_reason = "outside_layer_frame"
                    clip_warnings.append(
                        f"Layer {lbl.layer_index} label '{lbl.name}': bounding box extends "
                        f"outside layer frame ({bbox.left:.1f},{bbox.top:.1f},{right:.1f},"
                        f"{bottom:.1f} mm vs layer {ly.left_mm:.1f},{ly.top_mm:.1f},"
                        f"{l_right:.1f},{l_bottom:.1f} mm)."
                    )
    return clip_warnings


def origin_inspect_graph(
    client: OriginBridgeClient,
    *,
    graph_name: str,
    target: str | None = None,
) -> GraphInspection:
    """Inspect a graph's exact physical layer geometry, axis ticks, plotted datasets, and labels."""
    bound = client.for_target(target)
    script = build_inspect_graph_script(graph_name)
    res = _run_and_check(
        bound, script, capture_log=True, read_only=True, operation="origin_inspect_graph"
    )
    raw_log = str(res.get("log") or "")
    records = _parse_sentinel_records(raw_log)
    label_texts = _parse_label_texts(raw_log)

    page_info: dict[str, Any] | None = None
    layers: list[LayerInfo] = []
    datasets: list[PlottedDatasetInfo] = []
    labels: list[GraphLabelInfo] = []
    label_meta: dict[tuple[int, str], list[str]] = {}
    layer_cmaps: dict[int, ColormapInfo] = {}
    plot_refs: list[list[str]] = []
    warnings: list[str] = []

    for rec in records:
        kind = rec[0] if rec else ""
        if kind == "PAGE" and len(rec) >= 8:
            unit = _safe_int(rec[6], 3)
            page_info = {
                "short_name": rec[1],
                "long_name": rec[2],
                "folder": rec[3],
                "width_mm": round(_safe_page_units_to_mm(_safe_float(rec[4]), unit), 3),
                "height_mm": round(_safe_page_units_to_mm(_safe_float(rec[5]), unit), 3),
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
        elif kind == "LAYER3D" and len(rec) >= 21:
            layers.append(
                LayerInfo(
                    layer_index=_safe_int(rec[1]),
                    left_mm=_safe_float(rec[2]),
                    top_mm=_safe_float(rec[3]),
                    width_mm=_safe_float(rec[4]),
                    height_mm=_safe_float(rec[5]),
                    fixed=_safe_int(rec[6]),
                    x_from=_safe_float(rec[7]),
                    x_to=_safe_float(rec[8]),
                    y_from=_safe_float(rec[9]),
                    y_to=_safe_float(rec[10]),
                    x_inc=_safe_float(rec[11]),
                    y_inc=_safe_float(rec[12]),
                    x_minor_ticks=_safe_int(rec[13]),
                    y_minor_ticks=_safe_int(rec[14]),
                    x_ticks=_safe_int(rec[15]),
                    y_ticks=_safe_int(rec[16]),
                    x_tick_length_pt=None,
                    x_mtick_length_pt=None,
                    y_tick_length_pt=None,
                    y_mtick_length_pt=None,
                    x_show_labels=None,
                    y_show_labels=None,
                    x_label_pt=None,
                    y_label_pt=None,
                    is_3d=True,
                    is_3d_gl=bool(_safe_int(rec[20])),
                    z_from=_safe_float(rec[17]),
                    z_to=_safe_float(rec[18]),
                    z_inc=_safe_float(rec[19]),
                )
            )
            warnings.append(
                f"Layer {rec[1]}: 3D tick lengths and labels are not available "
                "through the 2D readback."
            )
        elif kind == "PLOTREF" and len(rec) >= 5:
            plot_refs.append(rec)
        elif kind in ("PLOT", "PLOTY"):
            # Retain valid legacy records, including partial samples.
            try:
                dataset = (
                    _parse_y_plot_record(rec)
                    if kind == "PLOTY"
                    else _parse_xy_plot_record(
                        rec,
                        xyz=len(rec) > 13
                        or (
                            len(rec) > 12
                            and _record_int(rec[12]) in (103, 183, 184, 185, 240, 242, 243, 245)
                        ),
                    )
                )
                datasets.append(dataset)
                if not dataset.sample_readback_complete:
                    warnings.append(
                        f"Layer {dataset.layer_index} plot {dataset.plot_index}: "
                        f"incomplete {kind} record."
                    )
            except ValueError as exc:
                warnings.append(f"Incomplete {kind} record: {exc}.")
        elif kind == "PLOTREF":
            warnings.append("Incomplete PLOTREF record.")
            if len(rec) >= 3:
                li, pi = (_record_int(val) for val in rec[1:3])
                if li is not None and pi is not None and li > 0 and pi > 0:
                    datasets.append(
                        PlottedDatasetInfo(
                            layer_index=li,
                            plot_index=pi,
                            x_dataset="",
                            y_dataset="",
                            book_short_name="",
                            x_col="",
                            y_col="",
                            n_points=0,
                            native_plot_type=_record_int(rec[3]) if len(rec) > 3 else None,
                            data_kind="unknown",
                            sample_readback_complete=False,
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
        elif kind == "LABELMETA" and len(rec) >= 9:
            li_meta = _record_int(rec[1])
            if li_meta is not None and li_meta >= 1:
                label_meta[(li_meta, rec[2])] = rec
        elif kind == "CMAP" and len(rec) >= 7:
            li_cmap = _record_int(rec[1])
            if li_cmap is not None and li_cmap >= 1:
                pal_name = rec[2].strip() or None
                layer_cmaps[li_cmap] = ColormapInfo(
                    palette_name=pal_name,
                    palette_exists=None,
                    zmin=_optional_float(rec[3]),
                    zmax=_optional_float(rec[4]),
                    num_major_levels=_record_int(rec[5]),
                    num_minor_levels=_record_int(rec[6]),
                )

    if page_info is None:
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            f"Graph '{graph_name}' could not be inspected (no PAGE readback returned).",
            details={"graph_name": graph_name, "log": res.get("log", "")},
        )

    for ly in layers:
        if ly.layer_index in layer_cmaps:
            ly.colormap = layer_cmaps[ly.layer_index]

    for lbl in labels:
        key = (lbl.layer_index, lbl.name)
        if key in label_texts:
            lbl.text = label_texts[key]
        meta = label_meta.get(key)
        if meta is not None:
            left_u = _optional_float(meta[3])
            top_u = _optional_float(meta[4])
            width_u = _optional_float(meta[5])
            height_u = _optional_float(meta[6])
            # OriginPro 2027 always reports %B.left/top/width/height in 1/600 inch (page_unit=3).
            lbl.bbox = BoundingBox(
                left=round(page_units_to_mm(left_u, 3), 3) if left_u is not None else None,
                top=round(page_units_to_mm(top_u, 3), 3) if top_u is not None else None,
                width=round(page_units_to_mm(width_u, 3), 3) if width_u is not None else None,
                height=round(page_units_to_mm(height_u, 3), 3) if height_u is not None else None,
                unit="mm",
            )
            lbl.font_index = _record_int(meta[7])
            bg = _record_int(meta[8])
            lbl.background = bg
            lbl.frame_visible = (bg != 0) if bg is not None else None

    _assert_active_window_matches(str(page_info["short_name"]), graph_name, kind="graph")
    if not any(r and r[0] == "INSPECT_END" for r in records):
        warnings.append("Graph inspection output was incomplete (missing end marker).")

    # Shape-aware indexed range reads. A failed optional sample read never
    # erases already verified geometry, plot type or source identity.
    for ref in plot_refs:
        li, pi, native = (_record_int(val) for val in ref[1:4])
        if li is None or pi is None or native is None or li < 1 or pi < 1:
            warnings.append("Invalid PLOTREF index or native plot type.")
            continue
        source = ref[4]
        book, column = _split_dataset_ref(source)
        is_matrix = (
            source.startswith("[??]!")
            or bool(
                (range_match := _RANGE_REF.fullmatch(source))
                and re.match(r"\d+", range_match.group(2))
            )
            or (native in (105, 220, 226) and not column)
        )
        if is_matrix:
            matrix = PlottedDatasetInfo(
                layer_index=li,
                plot_index=pi,
                x_dataset="",
                y_dataset="",
                book_short_name=book,
                x_col="",
                y_col="",
                n_points=0,
                native_plot_type=native,
                source_range=source,
                z_range=source,
                data_kind="matrix",
                sample_readback_complete=False,
            )
            try:
                ml = [*build_activate_window_lines(graph_name), f"layer -s {li};"]
                vm_name = source.split("!", 1)[1] if source.startswith("[??]!") else None
                fs = FIELD_SEP
                if vm_name is not None:
                    sanitize_labtalk_identifier(vm_name, field_name="virtual_matrix_name")
                    ml += [
                        f"vmatrix __vm = {vm_name};",
                        "int __nr=__vm.nrows; int __nc=__vm.ncols; int __n=__nr*__nc;",
                        "int __mid=max(1,int((__n+1)/2));",
                        f'type "{SENTINEL}{fs}MATRIXVM{fs}$(__nr){fs}$(__nc){fs}'
                        f'$(__vm[1]){fs}$(__vm[__mid]){fs}$(__vm[__n])";',
                        f"range -wx __vmx = {pi};",
                        f"range -wy __vmy = {pi};",
                        f"range -wz __vmz = {pi};",
                        f'type "{SENTINEL}{fs}VMSRC{fs}%(__vmx){fs}%(__vmy){fs}%(__vmz)";',
                    ]
                else:
                    ml += [
                        f"range -w __rm = {pi};",
                        "int __nr=__rm.nrows; int __nc=__rm.ncols;",
                        "int __mr=max(1,int((__nr+1)/2)); int __mc=max(1,int((__nc+1)/2));",
                        f'type "{SENTINEL}{fs}MATRIXCELL{fs}$(__nr){fs}$(__nc){fs}'
                        f'$(__rm[1,1]){fs}$(__rm[__mr,__mc]){fs}$(__rm[__nr,__nc])";',
                    ]
                mr = _run_and_check(
                    bound,
                    "\n".join(ml) + "\n",
                    capture_log=True,
                    read_only=True,
                    operation="origin_inspect_graph(matrix samples)",
                )
                mrecords = _parse_sentinel_records(str(mr.get("log") or ""))
                mrec = next(
                    (r for r in mrecords if len(r) >= 6 and r[0] in ("MATRIXVM", "MATRIXCELL")),
                    None,
                )
                if mrec is None:
                    raise OriginMCPError(ErrorCode.LABTALK_RUNTIME_ERROR, "No matrix sample record")
                nr, nc = _safe_int(mrec[1]), _safe_int(mrec[2])
                if nr <= 0 or nc <= 0:
                    raise OriginMCPError(
                        ErrorCode.LABTALK_RUNTIME_ERROR, "Invalid matrix dimensions"
                    )
                matrix.matrix_rows, matrix.matrix_columns, matrix.n_points = nr, nc, nr * nc
                positions: tuple[Literal["first", "mid", "last"], ...] = (
                    "first",
                    "mid",
                    "last",
                )
                if mrec[0] == "MATRIXVM":
                    matrix.matrix_samples = [
                        MatrixSample(position=pos, index=idx, value=_optional_float(val))
                        for pos, idx, val in zip(
                            positions, (1, (nr * nc + 1) // 2, nr * nc), mrec[3:6], strict=True
                        )
                    ]
                    if vm_name is not None:
                        vrec = next(
                            (r for r in mrecords if len(r) >= 4 and r[0] == "VMSRC"),
                            None,
                        )
                        if vrec is not None:
                            resolved_book: str | None = None
                            resolved_sheet: str | None = None
                            chosen_range: str | None = None
                            for cand in (vrec[3], vrec[1], vrec[2]):
                                bk, sh = _split_range_book_sheet(cand)
                                if bk is not None and sh is not None:
                                    resolved_book, resolved_sheet = bk, sh
                                    chosen_range = cand.strip()
                                    break
                            is_resolved = resolved_book is not None and resolved_sheet is not None
                            matrix.vm_source = VirtualMatrixSourceInfo(
                                vm_name=vm_name,
                                book_short_name=resolved_book,
                                sheet_name=resolved_sheet,
                                data_range=chosen_range,
                                resolved=is_resolved,
                            )
                            if is_resolved and not matrix.book_short_name:
                                assert resolved_book is not None
                                matrix.book_short_name = resolved_book
                            elif not is_resolved:
                                warnings.append(
                                    f"Layer {li} plot {pi}: virtual matrix '{vm_name}' "
                                    "backing workbook could not be resolved."
                                )
                else:
                    matrix.matrix_samples = [
                        MatrixSample(position=pos, row=rr, column=cc, value=_optional_float(val))
                        for pos, (rr, cc), val in zip(
                            positions,
                            ((1, 1), ((nr + 1) // 2, (nc + 1) // 2), (nr, nc)),
                            mrec[3:6],
                            strict=True,
                        )
                    ]
                matrix.sample_readback_complete = True
            except (OriginMCPError, ValueError) as exc:
                warnings.append(
                    f"Layer {li} plot {pi}: matrix source verified, samples unavailable ({exc})."
                )
            datasets.append(matrix)
            continue
        y_only = native in (206, 219)  # raw Y-only box/violin/histogram
        xyz = native in (103, 183, 184, 185, 240, 242, 243, 245)
        lines = build_activate_window_lines(graph_name)
        lines += [f"layer -s {li};", f"range __dp = {pi};", "int __pt; get __dp -pt __pt;"]
        if y_only:
            lines += [
                f"range -w __ry = {pi};",
                "int __npts = __ry.GetSize();",
                "int __mid = max(1,int((__npts+1)/2));",
                f'type "{SENTINEL}{FIELD_SEP}PLOTY{FIELD_SEP}{li}{FIELD_SEP}{pi}{FIELD_SEP}'
                f"%(__ry){FIELD_SEP}$(__npts){FIELD_SEP}$(__ry[1]){FIELD_SEP}"
                f'$(__ry[__mid]){FIELD_SEP}$(__ry[__npts]){FIELD_SEP}$(__pt)";',
            ]
        else:
            lines += [
                f"range -wx __rx = {pi};",
                f"range -wy __ry = {pi};",
                "int __npts = __ry.GetSize();",
                "int __mid = max(1,int((__npts+1)/2));",
            ]
            if xyz:
                lines.append(f"range -wz __rz = {pi};")
            fs = FIELD_SEP
            prefix = (
                f"{SENTINEL}{fs}PLOT{fs}{li}{fs}{pi}{fs}%(__rx){fs}%(__ry){fs}$(__npts){fs}"
                f"$(__rx[1]){fs}$(__ry[1]){fs}$(__rx[__mid]){fs}$(__ry[__mid]){fs}"
                f"$(__rx[__npts]){fs}$(__ry[__npts]){fs}$(__pt)"
            )
            if xyz:
                prefix += f"{fs}%(__rz){fs}$(__rz[1]){fs}$(__rz[__mid]){fs}$(__rz[__npts])"
            lines.append(f'type "{prefix}";')
        lines += [
            "int __sc = 0; get __dp -c __sc;",
            "int __sw = 0; get __dp -w __sw;",
            "int __sd = 0; get __dp -d __sd;",
            "int __sk = 0; get __dp -k __sk;",
            "int __sz = 0; get __dp -z __sz;",
            f'type "{SENTINEL}{FIELD_SEP}PLOTSTYLE{FIELD_SEP}{li}{FIELD_SEP}{pi}{FIELD_SEP}'
            f'$(__sc){FIELD_SEP}$(__sw){FIELD_SEP}$(__sd){FIELD_SEP}$(__sk){FIELD_SEP}$(__sz)";',
        ]
        try:
            sampled = _run_and_check(
                bound,
                "\n".join(lines) + "\n",
                capture_log=True,
                read_only=True,
                operation="origin_inspect_graph(plot samples)",
            )
            readback = _parse_sentinel_records(str(sampled.get("log") or ""))
            r = next((r for r in readback if r and r[0] in ("PLOT", "PLOTY")), None)
            if r is None:
                raise OriginMCPError(
                    ErrorCode.LABTALK_RUNTIME_ERROR, "No indexed plot sample readback"
                )
            expected_record = "PLOTY" if y_only else "PLOT"
            if r[0] != expected_record:
                raise ValueError(f"Expected {expected_record}, received {r[0]}")
            dataset = _parse_y_plot_record(r) if y_only else _parse_xy_plot_record(r, xyz=xyz)
            if (dataset.layer_index, dataset.plot_index) != (li, pi):
                raise ValueError("Indexed plot sample readback does not match requested plot")
            dataset.source_range = source
            dataset.style = _parse_plot_style_record(readback, li, pi)
            if dataset.native_plot_type != native:
                dataset.sample_readback_complete = False
                # Preserve the native ID already verified by PLOTREF.
                dataset.native_plot_type = native
            if not dataset.sample_readback_complete:
                warnings.append(
                    f"Layer {li} plot {pi}: incomplete {expected_record} sample readback."
                )
            if not dataset.book_short_name:
                dataset.book_short_name = book
            if not dataset.y_col and column:
                dataset.y_col = column
                dataset.y_dataset = _canonical_dataset_ref(source)
            datasets.append(dataset)
        except (OriginMCPError, IndexError, ValueError) as exc:
            datasets.append(
                PlottedDatasetInfo(
                    layer_index=li,
                    plot_index=pi,
                    x_dataset="",
                    y_dataset=_canonical_dataset_ref(source) if column else "",
                    book_short_name=book,
                    x_col="",
                    y_col=column,
                    n_points=0,
                    native_plot_type=native,
                    source_range=source,
                    data_kind="unknown",
                    sample_readback_complete=False,
                )
            )
            warnings.append(
                f"Layer {li} plot {pi}: source/type verified, samples unavailable ({exc})."
            )

    readback_complete = not warnings
    warnings.extend(
        _check_label_bounds(
            labels,
            layers,
            page_width_mm=page_info["width_mm"],
            page_height_mm=page_info["height_mm"],
        )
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
        complete=readback_complete,
        warnings=warnings,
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
    target: str | None = None,
) -> ImportTableResult:
    """Stage a table to Windows Temp, import via ``impASC``, verify rows/samples, and clean up."""
    bound = client.for_target(target)
    with stage_file_for_origin(source_path, staging_root=staging_root) as staged:
        script = build_import_table_script(
            windows_path=staged.staged_windows_path,
            folder=folder,
            book_name=book_name,
            long_name=long_name,
            sparklines=sparklines,
        )
        res = _run_and_check(bound, script, capture_log=True, operation="origin_import_table")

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
                    designation=_CODE_DESIGNATION.get(_safe_int(rec[5])) if len(rec) > 5 else None,
                )
            )
        elif kind == "SAMPLE" and len(rec) >= 5:
            pos = rec[1]
            if pos in ("first", "mid", "last"):
                samples.append(
                    SampledPoint(
                        position=pos,  # type: ignore[arg-type]
                        row=_safe_int(rec[2], 1),
                        x=_optional_float(rec[3]),
                        y=_optional_float(rec[4]),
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

    sheet_name = imp_rec[6] if len(imp_rec) > 6 else ""
    sheet_index = _safe_int(imp_rec[7], 1) if len(imp_rec) > 7 else 1
    sheet_count = _safe_int(imp_rec[8], 1) if len(imp_rec) > 8 else 1

    return ImportTableResult(
        short_name=imp_rec[1],
        long_name=imp_rec[2],
        folder=imp_rec[3],
        sheet_name=sheet_name,
        sheet_index=sheet_index,
        sheet_count=sheet_count,
        rows=rows,
        cols=cols,
        columns=columns,
        sample_points=samples,
        source_path=source_path,
    )


# ---------------------------------------------------------------------------
# 5. origin_edit_worksheet
# ---------------------------------------------------------------------------


def _validate_non_overlapping_ranges(ranges: Sequence[RowRangeSpec]) -> list[RowRangeSpec]:
    """Validate that row deletion ranges do not overlap and return them sorted descending."""
    sorted_asc = sorted(ranges, key=lambda r: (r.start_row, r.end_row))
    for prev, curr in itertools.pairwise(sorted_asc):
        if curr.start_row <= prev.end_row:
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                (
                    f"Overlapping row deletion ranges [{prev.start_row}:{prev.end_row}] and "
                    f"[{curr.start_row}:{curr.end_row}] are not allowed."
                ),
                details={
                    "first": [prev.start_row, prev.end_row],
                    "second": [curr.start_row, curr.end_row],
                },
                hint="Merge overlapping row ranges before calling `origin_edit_worksheet`.",
            )
    return list(reversed(sorted_asc))


def _format_written_range(
    col_indices: Sequence[int],
    start_row: int,
    rows_written: int,
) -> str:
    """Format written cells as Excel/Origin-style ranges (e.g. ``'A1:C821'``)."""
    end_row = start_row + rows_written - 1
    sorted_cols = sorted(set(col_indices))
    runs: list[str] = []
    run_start = sorted_cols[0]
    run_end = sorted_cols[0]
    for col_idx in sorted_cols[1:]:
        if col_idx == run_end + 1:
            run_end = col_idx
        else:
            runs.append(
                f"{column_index_to_letter(run_start)}{start_row}:"
                f"{column_index_to_letter(run_end)}{end_row}"
            )
            run_start = run_end = col_idx
    runs.append(
        f"{column_index_to_letter(run_start)}{start_row}:{column_index_to_letter(run_end)}{end_row}"
    )
    return ",".join(runs)


def _normalize_write_columns(
    write_columns: Sequence[WriteColumnSpec],
    *,
    start_row: int,
) -> tuple[list[dict[str, Any]], int, list[int]]:
    """Validate shape, column uniqueness, and numeric finiteness for bulk worksheet writes."""
    if start_row < 1:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"start_row must be >= 1, got {start_row}.",
            details={"start_row": start_row},
        )
    seen_cols: set[int] = set()
    col_indices: list[int] = []
    expected_len: int | None = None
    payload: list[dict[str, Any]] = []

    for spec in write_columns:
        col_idx, col_letter = _resolve_col_letter(spec.column)
        if col_idx in seen_cols:
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                f"Duplicate target column '{col_letter}' (index {col_idx}) in write_columns.",
                details={"column": spec.column, "column_index": col_idx},
            )
        seen_cols.add(col_idx)
        col_indices.append(col_idx)

        if not spec.values:
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                f"write_columns entry for column '{col_letter}' cannot be empty.",
                details={"column": col_letter},
            )
        if expected_len is None:
            expected_len = len(spec.values)
        elif len(spec.values) != expected_len:
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                (
                    f"Inconsistent column lengths in write_columns: expected {expected_len}, "
                    f"got {len(spec.values)} for column '{col_letter}'."
                ),
                details={
                    "expected_length": expected_len,
                    "actual_length": len(spec.values),
                    "column": col_letter,
                },
            )

        clean_vals: list[float | int | str | None] = []
        for row_offset, v in enumerate(spec.values):
            if isinstance(v, bool):
                raise OriginMCPError(
                    ErrorCode.INVALID_REQUEST,
                    (
                        f"Boolean value at column '{col_letter}' row {start_row + row_offset} "
                        "is not supported; pass numeric, string, or null."
                    ),
                )
            if isinstance(v, float):
                if math.isinf(v):
                    raise OriginMCPError(
                        ErrorCode.INVALID_REQUEST,
                        (
                            f"Non-finite float ({v}) at column '{col_letter}' "
                            f"row {start_row + row_offset} is not allowed."
                        ),
                    )
                clean_vals.append(None if math.isnan(v) else v)
            else:
                clean_vals.append(v)

        payload.append(
            {
                "index": col_idx,
                "values": clean_vals,
                "long_name": spec.long_name,
                "units": spec.units,
                "comments": spec.comments,
                "designation": spec.designation,
            }
        )

    assert expected_len is not None
    return payload, expected_len, col_indices


def _resolve_worksheet_target(
    client: OriginBridgeClient,
    *,
    book_name: str,
    sheet_index: int | None,
    sheet_name: str | None,
) -> tuple[int, str, str]:
    """Validate workbook/sheet selectors via read-only LabTalk before mutating any sheet.

    Returns ``(resolved_sheet_index_1based, resolved_sheet_name, actual_book_name)``.
    """
    if sheet_index is not None and sheet_index < 1:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"sheet_index must be >= 1, got {sheet_index}.",
            details={"book_name": book_name, "sheet_index": sheet_index},
        )
    if sheet_name is not None and not sheet_name.strip():
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "sheet_name cannot be empty or whitespace.",
            details={"book_name": book_name},
        )

    fs = FIELD_SEP
    lines = [
        *build_activate_window_lines(book_name),
        "int __orig_active = page.active;",
        "int __nl = page.nlayers;",
        f'type "{SENTINEL}{fs}WKS_META{fs}%(page.name$){fs}$(__nl)";',
        "for (int __si = 1; __si <= __nl; __si++) {",
        "    page.active = __si;",
        "    string __sn$ = layer.name$;",
        f'    type "{SENTINEL}{fs}SHEET{fs}$(__si){fs}%(__sn$)";',
        "}",
        "page.active = __orig_active;",
    ]
    script = "\n".join(lines) + "\n"
    assert_labtalk_safe(script)
    res = _run_and_check(
        client,
        script,
        capture_log=True,
        read_only=True,
        operation="origin_edit_worksheet (sheet check)",
    )
    records = _parse_sentinel_records(str(res.get("log") or ""))
    meta_rec: list[str] | None = None
    sheets: list[tuple[int, str]] = []
    for rec in records:
        if rec and rec[0] == "WKS_META" and len(rec) >= 3:
            meta_rec = rec
        elif rec and rec[0] == "SHEET" and len(rec) >= 3:
            sheets.append((_safe_int(rec[1], 1), rec[2]))

    if meta_rec is None:
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            f"Could not inspect worksheets of '{book_name}': no WKS_META confirmation.",
            details={"book_name": book_name, "log": res.get("log", "")},
        )
    actual_book = meta_rec[1]
    _assert_active_window_matches(actual_book, book_name, kind="workbook")

    # Fallback when a minimal mock doesn't emit SHEET records (e.g. legacy single-sheet mocks).
    nlayers = _safe_int(meta_rec[2], len(sheets))
    if not sheets and nlayers > 0:
        sheets = [(i, f"Sheet{i}" if i > 1 else "") for i in range(1, nlayers + 1)]
    if nlayers <= 0 or not sheets:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"Workbook '{actual_book}' contains no worksheets.",
            details={"book_name": actual_book},
        )

    sheet_by_idx = dict(sheets)
    sheet_names_list = [name for _, name in sheets]

    if sheet_index is None and sheet_name is None:
        return 1, sheet_by_idx.get(1, ""), actual_book

    idx_from_index: int | None = None
    if sheet_index is not None:
        if sheet_index > nlayers:
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                (
                    f"sheet_index={sheet_index} out of range for workbook '{actual_book}' "
                    f"(1..{nlayers})."
                ),
                details={
                    "book_name": actual_book,
                    "sheet_index": sheet_index,
                    "sheet_count": nlayers,
                    "available_sheets": sheet_names_list,
                },
            )
        idx_from_index = sheet_index

    idx_from_name: int | None = None
    if sheet_name is not None:
        matches = [idx for idx, nm in sheets if nm == sheet_name]
        if not matches:
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                f"Worksheet '{sheet_name}' not found in workbook '{actual_book}'.",
                details={
                    "book_name": actual_book,
                    "sheet_name": sheet_name,
                    "available_sheets": sheet_names_list,
                },
            )
        idx_from_name = matches[0]

    if idx_from_index is not None and idx_from_name is not None and idx_from_index != idx_from_name:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            (
                f"sheet_index={idx_from_index} ('{sheet_by_idx.get(idx_from_index, '')}') "
                f"disagrees with sheet_name='{sheet_name}' (index {idx_from_name})."
            ),
            details={
                "book_name": actual_book,
                "sheet_index": idx_from_index,
                "sheet_name": sheet_name,
                "name_resolved_index": idx_from_name,
            },
        )

    resolved_idx = idx_from_index if idx_from_index is not None else int(idx_from_name)  # type: ignore[arg-type]
    return resolved_idx, sheet_by_idx.get(resolved_idx, ""), actual_book


def origin_edit_worksheet(
    client: OriginBridgeClient,
    *,
    book_name: str,
    sheet_index: int | None = None,
    sheet_name: str | None = None,
    derived_columns: Sequence[DerivedColumnSpec] = (),
    column_metadata: Sequence[ColumnMetadataSpec] = (),
    delete_rows: Sequence[RowRangeSpec] = (),
    write_columns: Sequence[WriteColumnSpec] = (),
    start_row: int = 1,
    tail_policy: TailPolicy = "clear_target_cols",
    target: str | None = None,
) -> EditWorksheetResult:
    """Safely update an existing worksheet in-place (bulk write, derive cols, metadata, deletes).

    Targets an existing workbook and worksheet by 1-based ``sheet_index`` (bounds-checked) and/or
    exact ``sheet_name``, never calling ``newbook`` or recreating the sheet so existing graph
    curve bindings remain intact.
    """
    if sheet_index is not None and sheet_index < 1:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"sheet_index must be >= 1, got {sheet_index}.",
            details={"book_name": book_name, "sheet_index": sheet_index},
        )
    if sheet_name is not None and not sheet_name.strip():
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "sheet_name cannot be empty or whitespace.",
            details={"book_name": book_name},
        )
    if tail_policy not in ("clear_target_cols", "preserve_tail"):
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"Invalid tail_policy {tail_policy!r}; expected 'clear_target_cols' or "
            "'preserve_tail'.",
        )

    ordered_deletes = _validate_non_overlapping_ranges(delete_rows)
    write_payload: list[dict[str, Any]] = []
    rows_written = 0
    written_range: str | None = None
    endpoint_samples: list[ColumnEndpointSample] = []
    resolved_index = 1 if sheet_index is None else sheet_index
    resolved_sheet_name = sheet_name or ""

    if write_columns:
        write_payload, rows_written, col_indices = _normalize_write_columns(
            write_columns,
            start_row=start_row,
        )
        written_range = _format_written_range(col_indices, start_row, rows_written)

    bound = client.for_target(target)
    has_labtalk_edits = bool(derived_columns or column_metadata or ordered_deletes)

    # 1. Native in-place bulk write RPC (preserves curve references, avoids LabTalk escaping).
    if write_payload:
        try:
            write_res = bound.write_worksheet(
                book_name=book_name,
                columns=write_payload,
                sheet_index=sheet_index,
                sheet_name=sheet_name,
                start_row=start_row,
                tail_policy=tail_policy,
            )
        except OriginMCPError as exc:
            if (
                exc.code == ErrorCode.INVALID_REQUEST
                and "Unknown bridge RPC method" in exc.message
                and "write_worksheet" in exc.message
            ):
                raise OriginMCPError(
                    ErrorCode.INVALID_REQUEST,
                    (
                        "Connected Origin bridge does not support the native 'write_worksheet' "
                        "RPC. Upgrade the Windows Bridge together with origin-mcp and reopen "
                        "Origin."
                    ),
                    details={"method": "write_worksheet", "bridge_error": exc.message},
                    hint="Reinstall the matching Windows Origin Bridge version.",
                ) from exc
            raise

        actual_book = str(write_res.get("book_name") or book_name)
        _assert_active_window_matches(actual_book, book_name, kind="workbook")
        resolved_index = int(write_res.get("sheet_index") or 1)
        resolved_sheet_name = str(write_res.get("sheet_name") or "")
        rows_written = int(write_res.get("rows_written") or rows_written)

        for sample in write_res.get("endpoint_samples") or []:
            c_idx = int(sample["index"])
            endpoint_samples.append(
                ColumnEndpointSample(
                    index=c_idx,
                    letter=column_index_to_letter(c_idx),
                    first=sample.get("first"),
                    mid=sample.get("mid"),
                    last=sample.get("last"),
                )
            )

        if not has_labtalk_edits:
            columns_out: list[ColumnSummary] = []
            for c_info in write_res.get("columns") or []:
                c_idx = int(c_info["index"])
                raw_desig = c_info.get("designation")
                desig_typed: ColumnDesignation | None = (
                    raw_desig if raw_desig in _DESIGNATION_CODE else None
                )
                columns_out.append(
                    ColumnSummary(
                        index=c_idx,
                        letter=column_index_to_letter(c_idx),
                        long_name=str(c_info.get("long_name") or ""),
                        units=str(c_info.get("units") or ""),
                        comments=str(c_info.get("comments") or ""),
                        designation=desig_typed,
                    )
                )
            return EditWorksheetResult(
                book_name=actual_book,
                sheet_index=resolved_index,
                sheet_name=resolved_sheet_name,
                rows=int(write_res.get("rows") or 0),
                cols=int(write_res.get("cols") or 0),
                derived_columns_added=0,
                rows_deleted=0,
                rows_written=rows_written,
                written_range=written_range,
                endpoint_samples=endpoint_samples,
                columns=columns_out,
            )
    elif sheet_name is not None or (sheet_index is not None and sheet_index > 1):
        # Validate sheet bounds/name before executing any LabTalk mutation.
        resolved_index, resolved_sheet_name, _ = _resolve_worksheet_target(
            bound,
            book_name=book_name,
            sheet_index=sheet_index,
            sheet_name=sheet_name,
        )

    fs = FIELD_SEP
    lines: list[str] = [
        *build_activate_window_lines(book_name),
        f"page.active = {resolved_index};",
        "int __rows_before = wks.maxrows;",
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

    # Delete descending using Origin's atomic full-row method `wks.deleteRows(start, count)`.
    for rng in ordered_deletes:
        count = rng.end_row - rng.start_row + 1
        lines.append(f"wks.deleteRows({rng.start_row}, {count});")

    lines.extend(
        [
            "int __nrows = wks.maxrows;",
            "int __ncols = wks.ncols;",
            "string __sn$ = layer.name$;",
            f'type "{SENTINEL}{fs}WKS{fs}%(page.name$){fs}$(__nrows){fs}'
            f'$(__ncols){fs}$(__rows_before){fs}%(__sn$){fs}$(page.active)";',
            "for (int __ci = 1; __ci <= __ncols; __ci++) {",
            "    wks.col = __ci;",
            "    string __cl$ = wks.col.lname$;",
            "    string __cu$ = wks.col.unit$;",
            "    string __cc$ = wks.col.comment$;",
            f'    type "{SENTINEL}{fs}COL{fs}$(__ci){fs}%(__cl$){fs}%(__cu$){fs}'
            f'%(__cc$){fs}$(wks.col.type)";',
            "}",
        ]
    )
    script = "\n".join(lines) + "\n"
    assert_labtalk_safe(script)

    res = _run_and_check(bound, script, capture_log=True, operation="origin_edit_worksheet")
    records = _parse_sentinel_records(str(res.get("log") or ""))

    wks_rec: list[str] | None = None
    columns: list[ColumnSummary] = []
    for rec in records:
        kind = rec[0] if rec else ""
        if kind == "WKS" and len(rec) >= 5:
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
                    designation=_CODE_DESIGNATION.get(_safe_int(rec[5])) if len(rec) > 5 else None,
                )
            )

    if wks_rec is None:
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            f"Worksheet edit on '{book_name}' returned no WKS confirmation.",
            details={"book_name": book_name, "log": res.get("log", "")},
        )

    _assert_active_window_matches(wks_rec[1], book_name, kind="workbook")

    rows_after = _safe_int(wks_rec[2], 0)
    rows_before = _safe_int(wks_rec[4], rows_after)
    actual_deleted = max(0, rows_before - rows_after)
    if len(wks_rec) > 5 and not resolved_sheet_name:
        resolved_sheet_name = wks_rec[5]
    if len(wks_rec) > 6:
        resolved_index = _safe_int(wks_rec[6], resolved_index)

    return EditWorksheetResult(
        book_name=wks_rec[1],
        sheet_index=resolved_index,
        sheet_name=resolved_sheet_name,
        rows=rows_after,
        cols=_safe_int(wks_rec[3], 0),
        derived_columns_added=len(derived_columns),
        rows_deleted=actual_deleted,
        rows_written=rows_written,
        written_range=written_range,
        endpoint_samples=endpoint_samples,
        columns=columns,
    )


# ---------------------------------------------------------------------------
# 6. origin_compose_figure
# ---------------------------------------------------------------------------


def _parse_scale_record(rec: list[str]) -> LayerScaleInfo | None:
    """Strictly parse a ``SCALE`` sentinel record; return None if truncated or non-finite."""
    if len(rec) != 10 or rec[0] != "SCALE":
        return None
    li = _record_int(rec[1])
    x_from = _optional_float(rec[2])
    x_to = _optional_float(rec[3])
    x_inc = _optional_float(rec[4])
    y_from = _optional_float(rec[5])
    y_to = _optional_float(rec[6])
    y_inc = _optional_float(rec[7])
    x_rev = _record_int(rec[8])
    is_polar = _record_int(rec[9])
    if (
        li is None
        or li < 1
        or x_from is None
        or x_to is None
        or x_inc is None
        or y_from is None
        or y_to is None
        or y_inc is None
        or x_rev is None
        or is_polar is None
    ):
        return None
    return LayerScaleInfo(
        layer_index=li,
        x_from=x_from,
        x_to=x_to,
        x_inc=x_inc,
        y_from=y_from,
        y_to=y_to,
        y_inc=y_inc,
        x_reverse=x_rev,
        is_polar=bool(is_polar),
    )


def _parse_ref_circle_record(
    rec: list[str], reference_books: dict[int, str]
) -> ReferenceCircleInfo | None:
    """Strictly parse a ``REFCIRCLE`` sentinel record; return None if truncated or non-finite."""
    if len(rec) != 10 or rec[0] != "REFCIRCLE":
        return None
    li = _record_int(rec[1])
    pi = _record_int(rec[2])
    n_pts = _record_int(rec[3])
    a_first = _optional_float(rec[4])
    a_last = _optional_float(rec[5])
    r_first = _optional_float(rec[6])
    r_mid = _optional_float(rec[7])
    r_last = _optional_float(rec[8])
    native = _record_int(rec[9])
    if (
        li is None
        or li not in reference_books
        or pi is None
        or pi < 1
        or n_pts is None
        or n_pts <= 0
        or a_first is None
        or a_last is None
        or r_first is None
        or r_mid is None
        or r_last is None
        or native is None
    ):
        return None
    return ReferenceCircleInfo(
        layer_index=li,
        plot_index=pi,
        helper_book_short_name=reference_books[li],
        n_points=n_pts,
        angular_first=a_first,
        angular_last=a_last,
        radius_first=r_first,
        radius_mid=r_mid,
        radius_last=r_last,
        native_plot_type=native,
    )


def origin_compose_figure(
    client: OriginBridgeClient,
    *,
    layers: Sequence[LayerComposeSpec],
    folder: str | None = None,
    long_name: str | None = None,
    template: str = "origin",
    fit_page: bool = False,
    target: str | None = None,
) -> ComposeFigureResult:
    """Build a multi-layer physical-size figure and assert exact dataset bindings on readback."""
    if not layers:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "origin_compose_figure requires at least one layer specification.",
        )

    seen_layers: set[int] = set()
    for spec in layers:
        if spec.layer_index in seen_layers:
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                f"Duplicate layer_index {spec.layer_index} in origin_compose_figure.",
                details={"layer_index": spec.layer_index},
            )
        seen_layers.add(spec.layer_index)
        for plot in spec.plots:
            sanitize_labtalk_identifier(plot.book_short_name, field_name="book_short_name")

    safe_template = sanitize_template_name(template)
    template_key = normalize_template_name(safe_template)
    if template_key in {
        "violin",
        "pie",
        "heatmap",
        "image",
        "contour",
        "ternary",
        "polar",
        "polar_bar",
        "polarxrytheta",
        "radar",
        "candlestick",
        "hclose",
        "fillarea",
        "wirefrm",
        "cmap",
        "gl3d",
        "glcmap",
        "glmesh",
        "glwirefrm",
        "glwireface",
        "glxconst",
        "glyconst",
        "glwater3d",
        "gl3dbars",
        "gl3dscattermat",
        "gl3dvector",
        "gl3derror",
        "gltraject",
    }:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            f"Template '{safe_template}' requires specialized plot data, "
            "not the structured composer.",
            hint=(
                "Use origin_run_labtalk with the appropriate native plotting function "
                "(or plot_kind='polar_bar' with default template='origin'); no graph was created."
            ),
        )
    template_kind = _TEMPLATE_PLOT_KINDS.get(template_key, "line")

    # Resolve effective plot kinds and validate univariate/polar invariants upfront.
    requested_kinds = {p.plot_kind or template_kind for layer in layers for p in layer.plots}
    for spec in layers:
        for plot in spec.plots:
            eff_kind = plot.plot_kind or template_kind
            if eff_kind in UNIVARIATE_PLOT_KINDS and any(
                v is not None
                for v in (plot.expected_x_first, plot.expected_x_mid, plot.expected_x_last)
            ):
                raise OriginMCPError(
                    ErrorCode.INVALID_REQUEST,
                    f"Univariate plot_kind '{eff_kind}' has no X column; "
                    "expected_x_first/expected_x_mid/expected_x_last are not supported.",
                    details={"layer_index": spec.layer_index, "plot_kind": eff_kind},
                )

    has_polar_plot = any(k in POLAR_PLOT_KINDS for k in requested_kinds)
    has_non_polar_plot = any(k not in POLAR_PLOT_KINDS for k in requested_kinds)
    has_polar_config = any(s.polar is not None for s in layers)
    is_polar_template = template_key == "polarthetarbar"
    is_polar_figure = has_polar_plot or has_polar_config or is_polar_template

    if is_polar_figure:
        if has_non_polar_plot:
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                "Mixed polar and cartesian plots cannot be composed in a single figure.",
                hint=(
                    "Compose polar and cartesian panels as separate graphs, then combine them "
                    "with origin_merge_graphs."
                ),
            )
        if len(layers) > 1 or max(spec.layer_index for spec in layers) > 1:
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                "Multi-layer polar figures are not supported in origin_compose_figure.",
                hint=(
                    "Compose each polar panel as a single-layer graph, then combine them "
                    "with origin_merge_graphs."
                ),
            )
        if template_key not in {"origin", "polarthetarbar"}:
            raise OriginMCPError(
                ErrorCode.INVALID_REQUEST,
                f"Template '{safe_template}' is incompatible with polar_bar plots.",
                hint=(
                    "Omit template (defaults to PolarThetaRBar) or pass template='PolarThetaRBar'."
                ),
            )
        if template_key == "origin":
            safe_template = POLAR_BAR_TEMPLATE
    elif template_key == "origin" and len(requested_kinds) == 1:
        only_kind = next(iter(requested_kinds))
        if only_kind != "line":
            safe_template = _KIND_TEMPLATES[only_kind]

    bound = client.for_target(target)
    ordered = sorted(layers, key=lambda spec: spec.layer_index)
    max_layer = max(spec.layer_index for spec in ordered)

    fs = FIELD_SEP
    lines: list[str] = []
    if folder:
        lines.extend(build_ensure_folder_lines(folder))
    lines.append(f"win -t p {safe_template};")
    lines.append("string __gn$ = page.name$;")
    lines.append(f'type "{SENTINEL}{fs}CREATED{fs}%(__gn$)";')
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
        for p_idx, plot in enumerate(spec.plots, start=1):
            _, y_letter = _resolve_col_letter(plot.y_col)
            _, x_letter = _resolve_col_letter(plot.x_col)
            requested_kind = plot.plot_kind or template_kind
            lines.append(
                build_plot_command(
                    book_short_name=plot.book_short_name,
                    x_col=x_letter,
                    y_col=y_letter,
                    plot_kind=requested_kind,
                    layer_index=spec.layer_index,
                )
            )
            try:
                style_lines = build_curve_style_lines(
                    plot_index=p_idx,
                    color_hex=plot.color_hex,
                    fill_color_hex=plot.fill_color_hex,
                    border_color_hex=plot.border_color_hex,
                    width_pt=plot.width_pt,
                    line_style=plot.line_style,
                    bar_gap_pct=plot.bar_gap_pct,
                    symbol_size_pt=plot.symbol_size_pt,
                )
            except ValueError as exc:
                raise OriginMCPError(ErrorCode.INVALID_REQUEST, str(exc)) from exc
            lines.extend(style_lines)

            # Read each plot immediately: indexed ranges distinguish shared Y
            # datasets, and a later native abort still leaves verified progress.
            lines.append(f"range __dp = {p_idx};")
            lines.append("int __pt; get __dp -pt __pt;")
            if requested_kind in UNIVARIATE_PLOT_KINDS:
                lines.append(f"range -w __ry = {p_idx};")
                lines.append("int __npts = __ry.GetSize();")
                lines.append("int __mid = max(1, int((__npts + 1) / 2));")
                lines.append(
                    f'type "{SENTINEL}{fs}BINDY{fs}{spec.layer_index}{fs}{p_idx}{fs}%(__ry){fs}'
                    f'$(__npts){fs}$(__ry[1]){fs}$(__ry[__mid]){fs}$(__ry[__npts]){fs}$(__pt)";'
                )
            else:
                lines.append(f"range -wx __rx = {p_idx};")
                lines.append(f"range -wy __ry = {p_idx};")
                lines.append("int __npts = __ry.GetSize();")
                lines.append("int __mid = max(1, int((__npts + 1) / 2));")
                lines.append(
                    f'type "{SENTINEL}{fs}BIND{fs}{spec.layer_index}{fs}{p_idx}{fs}%(__rx){fs}'
                    f"%(__ry){fs}$(__npts){fs}$(__rx[1]){fs}$(__ry[1]){fs}"
                    f'$(__rx[__mid]){fs}$(__ry[__mid]){fs}$(__rx[__npts]){fs}$(__ry[__npts]){fs}$(__pt)";'
                )

        if is_polar_figure:
            polar = spec.polar or PolarAxisSpec()

            if polar.reference_circle is not None:
                ref = polar.reference_circle
                ref_plot_idx = len(spec.plots) + 1
                denom = ref.n_points - 1
                # A hidden newbook does not become active. Use its returned name for every write.
                lines.append('string __refbk$ = "";')
                lines.append("newbook sheet:=1 hidden:=1 result:=__refbk$;")
                lines.append(f'type "{SENTINEL}{fs}REFBOOK{fs}{spec.layer_index}{fs}%(__refbk$)";')
                lines.append('if ("%(__refbk$)" == "") { return; }')
                lines.append("range __refwks = [%(__refbk$)]1!;")
                lines.append("__refwks.ncols = 2;")
                lines.append(f"__refwks.maxrows = {ref.n_points};")
                lines.append("range __refx = [%(__refbk$)]1!1;")
                lines.append("range __refy = [%(__refbk$)]1!2;")
                lines.append(f"for (int __ri = 1; __ri <= {ref.n_points}; __ri++) {{")
                lines.append(f"    double __frac = (__ri - 1) / {denom};")
                lines.append(
                    f"    __refx[__ri] = (1 - __frac) * ({polar.angular_from:.17g}) + "
                    f"__frac * ({polar.angular_to:.17g});"
                )
                lines.append(f"    __refy[__ri] = {ref.radius:.17g};")
                lines.append("}")
                lines.append("win -a %(__gn$);")
                lines.append(f"layer -s {spec.layer_index};")
                lines.append(
                    f"plotxy iy:=[%(__refbk$)]1!(A,B) plot:=200 "
                    f"ogl:=[%(__gn$)]{spec.layer_index}! legend:=0;"
                )
                try:
                    ref_style_lines = build_curve_style_lines(
                        plot_index=ref_plot_idx,
                        color_hex=ref.color_hex,
                        width_pt=ref.width_pt,
                        line_style=ref.line_style,
                    )
                except ValueError as exc:
                    raise OriginMCPError(ErrorCode.INVALID_REQUEST, str(exc)) from exc
                lines.extend(ref_style_lines)
                lines.append(f"range __rcp = {ref_plot_idx};")
                lines.append(f"range -wx __rcx = {ref_plot_idx};")
                lines.append(f"range -wy __rcy = {ref_plot_idx};")
                lines.append("int __rcpt; get __rcp -pt __rcpt;")
                lines.append("int __rcn = __rcy.GetSize();")
                lines.append("int __rcmid = max(1, int((__rcn + 1) / 2));")
                lines.append(
                    f'type "{SENTINEL}{fs}REFCIRCLE{fs}{spec.layer_index}{fs}{ref_plot_idx}{fs}'
                    f"$(__rcn){fs}$(__rcx[1]){fs}$(__rcx[__rcn]){fs}"
                    f'$(__rcy[1]){fs}$(__rcy[__rcmid]){fs}$(__rcy[__rcn]){fs}$(__rcpt)";'
                )

            # Apply orientation and both scales after all plots. The overlay can reset
            # angular tick intervals as well as radial bounds through Origin's auto-rescale.
            dir_code = 1 if polar.angular_direction == "cw" else 0
            lines.append(f"layer -z {polar.angular_zero_deg:.17g}, {dir_code};")
            lines.append(f"layer.x.from = {polar.angular_from:.17g};")
            lines.append(f"layer.x.to = {polar.angular_to:.17g};")
            if polar.angular_inc is not None:
                lines.append(f"layer.x.inc = {polar.angular_inc:.17g};")
            if polar.radial_from is not None:
                lines.append(f"layer.y.from = {polar.radial_from:.17g};")
            if polar.radial_to is not None:
                lines.append(f"layer.y.to = {polar.radial_to:.17g};")
            if polar.radial_inc is not None:
                lines.append(f"layer.y.inc = {polar.radial_inc:.17g};")
            lines.append(
                f'type "{SENTINEL}{fs}SCALE{fs}{spec.layer_index}{fs}'
                f"$(layer.x.from){fs}$(layer.x.to){fs}$(layer.x.inc){fs}"
                f'$(layer.y.from){fs}$(layer.y.to){fs}$(layer.y.inc){fs}$(layer.x.reverse){fs}1";'
            )

    if fit_page:
        lines.append("pfit2l margin:=tight;")

    # Final completion marker comes after every indexed binding readback.
    lines.append('string __gfp$ = "";')
    lines.append("pe_path page:=page.name$ path:=__gfp$;")
    lines.append(
        f'type "{SENTINEL}{fs}COMPOSED{fs}%(__gn$){fs}%(page.longname$){fs}%(__gfp$){fs}'
        f'$(page.width){fs}$(page.height){fs}$(page.unit){fs}$(page.nlayers)";'
    )
    script = "\n".join(lines) + "\n"
    assert_labtalk_safe(script)

    failure: OriginMCPError | None = None
    try:
        res = _run_and_check(bound, script, capture_log=True, operation="origin_compose_figure")
    except OriginMCPError as exc:
        failure = exc
        res = {"log": exc.details.get("log", "")}
    records = _parse_sentinel_records(str(res.get("log") or ""))
    if failure is not None and not any(
        len(r) > 1 and r[0] in ("CREATED", "COMPOSED", "REFBOOK") for r in records
    ):
        # Connectivity, blocked UI and timeout hints must remain unchanged.
        raise failure

    composed_rec: list[str] | None = None
    bindings_by_key: dict[tuple[int, int], PlottedDatasetInfo] = {}
    scales_by_layer: dict[int, LayerScaleInfo] = {}
    reference_books: dict[int, str] = {}
    ref_circles_by_layer: dict[int, ReferenceCircleInfo] = {}
    warnings: list[str] = []

    for rec in records:
        kind = rec[0] if rec else ""
        if kind == "COMPOSED" and len(rec) >= 8:
            composed_rec = rec
        elif kind == "BIND":
            try:
                binding = _parse_xy_plot_record(rec)
                bindings_by_key[(binding.layer_index, binding.plot_index)] = binding
            except ValueError:
                continue
        elif kind == "BINDY":
            try:
                binding = _parse_y_plot_record(rec)
                bindings_by_key[(binding.layer_index, binding.plot_index)] = binding
            except ValueError:
                continue
        elif kind == "SCALE":
            parsed_scale = _parse_scale_record(rec)
            if parsed_scale is not None:
                scales_by_layer[parsed_scale.layer_index] = parsed_scale
        elif kind == "REFBOOK" and len(rec) == 3:
            ref_layer = _record_int(rec[1])
            if ref_layer is not None and ref_layer > 0 and rec[2]:
                reference_books[ref_layer] = rec[2]
        elif kind == "REFCIRCLE":
            parsed_rc = _parse_ref_circle_record(rec, reference_books)
            if parsed_rc is not None:
                ref_circles_by_layer[parsed_rc.layer_index] = parsed_rc

    verified: list[PlottedDatasetInfo] = []
    verified_scales: list[LayerScaleInfo] = []
    verified_ref_circles: list[ReferenceCircleInfo] = []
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
            expected_x_ref = f"{plot.book_short_name}_{expected_x_col}"
            requested_kind = plot.plot_kind or template_kind
            is_univariate = requested_kind in UNIVARIATE_PLOT_KINDS
            actual.requested_plot_kind = requested_kind
            before = len(mismatches)
            if not actual.sample_readback_complete:
                mismatches.append(
                    {"layer": spec.layer_index, "plot": p_idx, "reason": "incomplete_readback"}
                )
                continue
            expected_native_ids = _EXPECTED_NATIVE_PLOT_IDS[requested_kind]
            if actual.native_plot_type not in expected_native_ids:
                mismatches.append(
                    {
                        "layer": spec.layer_index,
                        "plot": p_idx,
                        "reason": "plot_type_mismatch",
                        "requested_kind": requested_kind,
                        "expected": (
                            PLOT_TYPE_IDS[requested_kind]
                            if len(expected_native_ids) == 1
                            else sorted(expected_native_ids)
                        ),
                        "actual": actual.native_plot_type,
                    }
                )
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
            elif not is_univariate and actual.x_dataset.lower() != expected_x_ref.lower():
                mismatches.append(
                    {
                        "layer": spec.layer_index,
                        "plot": p_idx,
                        "reason": "x_column_mismatch",
                        "expected_x_col": expected_x_col,
                        "actual_x_col": actual.x_col,
                        "expected": expected_x_ref,
                        "actual": actual.x_dataset,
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
                checks: list[tuple[str, float | None, float | None]] = [
                    ("y_mid", plot.expected_y_mid, sample_map["mid"].y),
                ]
                if not is_univariate:
                    checks.extend(
                        [
                            ("x_first", plot.expected_x_first, sample_map["first"].x),
                            ("x_mid", plot.expected_x_mid, sample_map["mid"].x),
                            ("x_last", plot.expected_x_last, sample_map["last"].x),
                        ]
                    )
                for field_label, expected_val, actual_val in checks:
                    if expected_val is not None and (
                        actual_val is None or abs(actual_val - expected_val) > plot.tolerance
                    ):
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
            if len(mismatches) == before:
                verified.append(actual)

        if is_polar_figure:
            polar = spec.polar or PolarAxisSpec()
            scale = scales_by_layer.get(spec.layer_index)
            if scale is None:
                mismatches.append(
                    {
                        "layer": spec.layer_index,
                        "reason": "incomplete_scale_readback",
                    }
                )
            else:
                verified_scales.append(scale)
                warnings.append(
                    f"Layer {spec.layer_index}: polar zero ({polar.angular_zero_deg:g} deg) "
                    f"and direction ({polar.angular_direction}) were set via `layer -z`, "
                    "which Origin LabTalk does not expose as a readable property; verify "
                    "visually with origin_render_preview."
                )
                scale_tol = 1e-3
                for label, exp_val, act_val in (
                    ("angular_from", polar.angular_from, scale.x_from),
                    ("angular_to", polar.angular_to, scale.x_to),
                    ("angular_inc", polar.angular_inc, scale.x_inc),
                    ("radial_from", polar.radial_from, scale.y_from),
                    ("radial_to", polar.radial_to, scale.y_to),
                    ("radial_inc", polar.radial_inc, scale.y_inc),
                ):
                    if exp_val is not None and abs(act_val - exp_val) > scale_tol:
                        warnings.append(
                            f"Layer {spec.layer_index} polar {label}: "
                            f"requested {exp_val:g}, Origin readback {act_val:g}."
                        )

            if polar.reference_circle is not None:
                ref = polar.reference_circle
                ref_plot_idx = len(spec.plots) + 1
                rc = ref_circles_by_layer.get(spec.layer_index)
                if rc is None:
                    mismatches.append(
                        {
                            "layer": spec.layer_index,
                            "plot": ref_plot_idx,
                            "reason": "incomplete_reference_circle_readback",
                        }
                    )
                else:
                    rc_tol = 1e-3
                    rc_bad = (
                        rc.plot_index != ref_plot_idx
                        or rc.native_plot_type != 200
                        or rc.n_points != ref.n_points
                        or abs(rc.angular_first - polar.angular_from) > rc_tol
                        or abs(rc.angular_last - polar.angular_to) > rc_tol
                        or abs(rc.radius_first - ref.radius) > rc_tol
                        or abs(rc.radius_mid - ref.radius) > rc_tol
                        or abs(rc.radius_last - ref.radius) > rc_tol
                    )
                    if rc_bad:
                        mismatches.append(
                            {
                                "layer": spec.layer_index,
                                "plot": ref_plot_idx,
                                "reason": "reference_circle_mismatch",
                                "expected_native_plot_type": 200,
                                "actual_native_plot_type": rc.native_plot_type,
                                "expected_n_points": ref.n_points,
                                "actual_n_points": rc.n_points,
                                "expected_radius": ref.radius,
                                "actual_radii": [rc.radius_first, rc.radius_mid, rc.radius_last],
                                "expected_angular_span": [polar.angular_from, polar.angular_to],
                                "actual_angular_span": [rc.angular_first, rc.angular_last],
                            }
                        )
                    else:
                        verified_ref_circles.append(rc)

    reference_book_details = (
        {"reference_circle_workbooks": list(reference_books.values())} if reference_books else {}
    )
    if failure is not None or composed_rec is None:
        created = next(
            (r[1] for r in records if len(r) > 1 and r[0] in ("CREATED", "COMPOSED")), None
        )
        diagnostic = {
            "graph_name": created,
            **reference_book_details,
            "completed_bindings": sum(b.sample_readback_complete for b in bindings_by_key.values()),
            "verified_bindings": [b.model_dump() for b in verified],
            "mismatches": mismatches,
        }
        if failure is not None:
            failure.details.update(diagnostic)
            if created:
                extra_hint = "Inspect the partially created graph before retrying."
                failure.hint = f"{failure.hint} {extra_hint}" if failure.hint else extra_hint
            raise failure
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            "origin_compose_figure received no COMPOSED readback from Origin.",
            details={"log": res.get("log", ""), **diagnostic},
            hint="Inspect the partially created graph before retrying." if created else None,
        )

    if mismatches:
        polar_readback_failed = any(
            m["reason"]
            in {
                "incomplete_scale_readback",
                "incomplete_reference_circle_readback",
                "reference_circle_mismatch",
            }
            for m in mismatches
        )
        raise OriginMCPError(
            ErrorCode.DATA_BINDING_MISMATCH,
            (
                "Polar figure readback failed."
                if polar_readback_failed
                else f"Data-binding readback failed for {len(mismatches)} plotted dataset(s)."
            ),
            details={
                "graph_name": composed_rec[1],
                **reference_book_details,
                "mismatches": mismatches,
            },
            hint=(
                "Inspect the graph and its reference-circle workbook before retrying."
                if polar_readback_failed
                else "Verify workbook short names via `origin_import_table` or "
                "`origin_list_project` (remember `newbook` appends a counter such as `Data1`)."
            ),
        )

    unit = _safe_int(composed_rec[6], 3)
    return ComposeFigureResult(
        short_name=composed_rec[1],
        long_name=composed_rec[2],
        folder=composed_rec[3],
        nlayers=_safe_int(composed_rec[7], len(ordered)),
        width_mm=round(_safe_page_units_to_mm(_safe_float(composed_rec[4]), unit), 3),
        height_mm=round(_safe_page_units_to_mm(_safe_float(composed_rec[5]), unit), 3),
        verified_bindings=verified,
        layer_scales=verified_scales,
        reference_circles=verified_ref_circles,
        warnings=warnings,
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
    target: str | None = None,
) -> StyleLayersResult:
    """Apply declarative publication-grade styling across layers (cartesian or polar)."""
    if not layers:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "origin_style_layers requires at least one LayerStyleSpec.",
        )

    fs = FIELD_SEP
    lines: list[str] = [*build_activate_window_lines(graph_name)]
    corner_requests: list[tuple[int, str, CornerTickCheckResult, bool]] = []

    def _polar_aware(
        layer_spec: LayerStyleSpec,
        axis_field: str,
        shared_field: str,
    ) -> float | None:
        if not layer_spec.polar:
            axis_val: float | None = getattr(layer_spec, axis_field)
            if axis_val is not None:
                return axis_val
            shared_val: float | None = getattr(layer_spec, shared_field)
            return shared_val
        explicit = layer_spec.model_fields_set
        if axis_field in explicit:
            val: float | None = getattr(layer_spec, axis_field)
            return val
        if shared_field in explicit:
            sval: float | None = getattr(layer_spec, shared_field)
            return sval
        return None

    for spec in layers:
        lines.append(f"layer -s {spec.layer_index};")
        # Keep the Cartesian sizing contract. Polar styles use points or axis data values
        # and do not need to change the layer's geometry units or scaling mode.
        if not spec.polar:
            lines.append("layer.unit = 4;")
            lines.append("layer.fixed = 1;")
        fields_set = spec.model_fields_set

        x_th = _polar_aware(spec, "x_thickness_pt", "box_thickness_pt")
        y_th = _polar_aware(spec, "y_thickness_pt", "box_thickness_pt")
        if x_th is not None:
            lines.append(f"layer.x.thickness = {x_th:g};")
        if y_th is not None:
            lines.append(f"layer.y.thickness = {y_th:g};")
        if spec.closed_box and not spec.polar and spec.box_thickness_pt is not None:
            th = spec.box_thickness_pt
            lines.append(f"layer.x2.thickness = {th:g}; layer.y2.thickness = {th:g};")

        for axis, major, minor in (
            ("x", spec.x_major_ticks, spec.x_minor_tick_dir),
            ("y", spec.y_major_ticks, spec.y_minor_tick_dir),
        ):
            if spec.polar:
                if f"{axis}_major_ticks" not in fields_set:
                    major = None
                if f"{axis}_minor_tick_dir" not in fields_set:
                    minor = None
            if major is None and minor is None:
                continue
            tick_property = f"layer.{axis}.ticks"
            new_mask = tick_mode_to_bitmask(major or "none", minor or "none")
            if spec.polar and (major is None or minor is None):
                # Origin stores the major and minor directions in separate pairs of bits.
                preserve_mask = 3 if major is None else 12
                lines.append(f"{tick_property} = ({tick_property} & {preserve_mask}) + {new_mask};")
            else:
                lines.append(f"{tick_property} = {new_mask};")
        if spec.closed_box and not spec.polar:
            # Note: Do NOT set `layer.x2.showLabels = 0` — in Origin 2027 it aliases and hides
            # primary `layer.x.showLabels`! Setting `x2.ticks = 0` / `y2.ticks = 0` cleanly
            # hides top/right ticks and labels while preserving bottom/left tick labels.
            lines.append("layer.x2.ticks = 0; layer.y2.ticks = 0;")

        x_tl = _polar_aware(spec, "x_tick_length_pt", "tick_length_pt")
        y_tl = _polar_aware(spec, "y_tick_length_pt", "tick_length_pt")
        if x_tl is not None:
            lines.append(f"layer.x.tickLength = {x_tl:g};")
        if y_tl is not None:
            lines.append(f"layer.y.tickLength = {y_tl:g};")

        x_mtl = _polar_aware(spec, "x_minor_tick_length_pt", "minor_tick_length_pt")
        y_mtl = _polar_aware(spec, "y_minor_tick_length_pt", "minor_tick_length_pt")
        if x_mtl is not None:
            lines.append(f"layer.x.mtickLength = {x_mtl:g};")
        if y_mtl is not None:
            lines.append(f"layer.y.mtickLength = {y_mtl:g};")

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
        x_count = spec.x_minor_ticks if not spec.polar or "x_minor_ticks" in fields_set else None
        y_count = spec.y_minor_ticks if not spec.polar or "y_minor_ticks" in fields_set else None
        if x_count is not None:
            lines.append(f"layer.x.minorTicks = {x_count};")
        if y_count is not None:
            lines.append(f"layer.y.minorTicks = {y_count};")
        if spec.x_reverse is not None:
            lines.append(f"layer.x.reverse = {1 if spec.x_reverse else 0};")

        if spec.x_show_labels is not None:
            lines.append(f"layer.x.showLabels = {1 if spec.x_show_labels else 0};")
        elif not spec.polar:
            lines.append("layer.x.showLabels = 1;")
        if spec.y_show_labels is not None:
            lines.append(f"layer.y.showLabels = {1 if spec.y_show_labels else 0};")
        elif not spec.polar:
            lines.append("layer.y.showLabels = 1;")

        x_lpt = _polar_aware(spec, "x_tick_label_pt", "tick_label_pt")
        y_lpt = _polar_aware(spec, "y_tick_label_pt", "tick_label_pt")
        if x_lpt is not None:
            lines.append(f"layer.x.label.pt = {x_lpt:g};")
        if y_lpt is not None:
            lines.append(f"layer.y.label.pt = {y_lpt:g};")

        for curve in spec.curves:
            try:
                lines.extend(
                    build_curve_style_lines(
                        plot_index=curve.plot_index,
                        color_hex=curve.color_hex,
                        fill_color_hex=curve.fill_color_hex,
                        border_color_hex=curve.border_color_hex,
                        width_pt=curve.width_pt,
                        line_style=curve.line_style,
                        bar_gap_pct=curve.bar_gap_pct,
                        symbol_size_pt=curve.symbol_size_pt,
                    )
                )
            except ValueError as exc:
                raise OriginMCPError(
                    ErrorCode.INVALID_REQUEST,
                    str(exc),
                    details={"plot_index": curve.plot_index},
                ) from exc

        if spec.remove_default_titles:
            lines.append("if (exist(xb, 16) == 16) { label -r xb; }")
            lines.append("if (exist(yl, 16) == 16) { label -r yl; }")
            lines.append("if (exist(legend, 16) == 16) { label -r legend; }")

        if check_corner_minor_ticks:
            for axis, axis_from, axis_to, inc, count in (
                ("x", spec.x_from, spec.x_to, spec.x_inc, x_count),
                ("y", spec.y_from, spec.y_to, spec.y_inc, y_count),
            ):
                if axis_from is None or axis_to is None or inc is None:
                    continue
                if count is None and not spec.polar:
                    continue
                try:
                    # Validate the requested bounds before dispatch, even when the count is live.
                    check = validate_corner_minor_tick(
                        axis_from=axis_from, axis_to=axis_to, inc=inc, minor_ticks=count or 0
                    )
                except ValueError as exc:
                    raise OriginMCPError(ErrorCode.INVALID_REQUEST, str(exc)) from exc
                if count is None:
                    lines.append(
                        f'type "{SENTINEL}{fs}MINORTICKS{fs}{len(corner_requests)}{fs}'
                        f'$(page.active){fs}$(layer.{axis}.minorTicks)";'
                    )
                corner_requests.append((spec.layer_index, axis, check, count is None))

    lines.append(f'type "{SENTINEL}{fs}STYLED{fs}%(page.name$)";')
    script = "\n".join(lines) + "\n"
    assert_labtalk_safe(script)
    bound = client.for_target(target)
    res = _run_and_check(bound, script, capture_log=True, operation="origin_style_layers")

    records = _parse_sentinel_records(str(res.get("log") or ""))
    styled_rec = next((r for r in records if r and r[0] == "STYLED" and len(r) >= 2), None)
    if styled_rec is None:
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            f"origin_style_layers on '{graph_name}' returned no STYLED completion sentinel.",
            details={"graph_name": graph_name, "log": res.get("log", "")},
        )
    _assert_active_window_matches(styled_rec[1], graph_name, kind="graph")

    live_counts: dict[tuple[int, int], int] = {}
    for rec in records:
        if len(rec) == 4 and rec[0] == "MINORTICKS":
            request_index, layer_index, count = map(_record_int, rec[1:])
            if (
                request_index is not None
                and layer_index is not None
                and count is not None
                and count >= 0
            ):
                live_counts[request_index, layer_index] = count

    corner_checks: list[CornerTickCheckResult] = []
    warnings: list[str] = []
    for i, (layer_index, axis, check, needs_readback) in enumerate(corner_requests):
        label = f"Layer {layer_index} {axis.upper()}-axis"
        if needs_readback:
            actual = live_counts.get((i, layer_index))
            if actual is None:
                warnings.append(
                    f"{label}: Skipped corner check because minor tick count could not be read."
                )
                continue
            check = validate_corner_minor_tick(
                axis_from=check.axis_from, axis_to=check.axis_to, inc=check.inc, minor_ticks=actual
            )
        corner_checks.append(check)
        if not check.lands_on_minor_tick:
            warnings.append(f"{label}: {check.message}")

    return StyleLayersResult(
        graph_name=styled_rec[1],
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
    drift_tolerance: float = 0.02,
    target: str | None = None,
) -> PlaceLabelsResult:
    """Place labels with strict multi-round-trip ``pfit2l`` isolation and readback drift guard."""
    if not labels:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "origin_place_labels requires at least one LabelSpec.",
        )

    for lbl in labels:
        sanitize_labtalk_identifier(lbl.name, field_name="label.name")

    # Pin ONE resolved Origin PID across all sequential round-trips of this tool call.
    bound = client.for_target(target)
    fs = FIELD_SEP
    round_trips = 0
    width_mm: float | None = None
    height_mm: float | None = None

    # Resolve any physical `dy_mm` offsets using each layer's live (y.from, y.to, height_mm)
    # BEFORE pfit2l so outer headers/axis titles are included in pfit2l's bounding box.
    needs_geometry = any(lbl.dy_mm is not None for lbl in labels)
    layer_geom: dict[int, tuple[float, float, float]] = {}
    if needs_geometry:
        unique_layers = sorted({lbl.layer_index for lbl in labels if lbl.dy_mm is not None})
        geom_lines = [*build_activate_window_lines(graph_name)]
        for li in unique_layers:
            geom_lines.append(f"layer -s {li};")
            geom_lines.append("layer.unit = 4;")
            geom_lines.append(
                f'type "{SENTINEL}{fs}LGEOM{fs}{li}{fs}$(layer.y.from){fs}'
                f'$(layer.y.to){fs}$(layer.height)";'
            )
        geom_script = "\n".join(geom_lines) + "\n"
        assert_labtalk_safe(geom_script)
        geom_res = _run_and_check(
            bound,
            geom_script,
            capture_log=True,
            read_only=True,
            operation="origin_place_labels(read_geometry)",
        )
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
            try:
                target_y = compute_physical_offset_y(
                    y_from=y_from,
                    y_to=y_to,
                    height_mm=h_mm,
                    dy_mm=lbl.dy_mm,
                    edge=lbl.dy_edge,
                )
            except ValueError as exc:
                raise OriginMCPError(ErrorCode.INVALID_REQUEST, str(exc)) from exc
        resolved_targets.append((lbl, lbl.x, target_y))

    # Stage 1 (when run_pfit2l_first=True):
    # 1a. Instantiate labels first so pfit2l expands the page bounding box around outer titles.
    # 1b. Run pfit2l in its own dedicated round-trip (NEVER in the same script as label placement).
    if run_pfit2l_first:
        seed_lines: list[str] = [*build_activate_window_lines(graph_name)]
        for lbl, tx, ty in resolved_targets:
            seed_lines.append(f"layer -s {lbl.layer_index};")
            seed_lines.append(f"if (exist({lbl.name}, 16) == 16) {{ label -r {lbl.name}; }}")
            text_esc = escape_labtalk_string(lbl.text)
            seed_lines.append(f"label -s -n {lbl.name} _;")
            seed_lines.append(f'{lbl.name}.text$ = "{text_esc}";')
            seed_lines.append(
                f"{lbl.name}.attach = {lbl.attach}; "
                f"{lbl.name}.fsize = {lbl.fsize_pt:g}; "
                f"{lbl.name}.rotate = {lbl.rotate_deg:g}; "
                f"{lbl.name}.x = {tx:.6f}; "
                f"{lbl.name}.y = {ty:.6f};"
            )
        seed_script = "\n".join(seed_lines) + "\n"
        assert_labtalk_safe(seed_script)
        _run_and_check(
            bound, seed_script, capture_log=True, operation="origin_place_labels(seed_before_pfit)"
        )
        round_trips += 1

        pfit_script = build_pfit2l_script(graph_name, margin=pfit2l_margin)
        assert_labtalk_safe(pfit_script)
        pfit_res = _run_and_check(
            bound, pfit_script, capture_log=True, operation="origin_place_labels(pfit2l)"
        )
        round_trips += 1
        pfit_rec = next(
            (
                r
                for r in _parse_sentinel_records(str(pfit_res.get("log") or ""))
                if r and r[0] == "PFIT2L" and len(r) >= 5
            ),
            None,
        )
        if pfit_rec is None:
            raise OriginMCPError(
                ErrorCode.LABTALK_RUNTIME_ERROR,
                f"Stage 1 pfit2l on '{graph_name}' returned no PFIT2L confirmation.",
                details={"graph_name": graph_name, "log": pfit_res.get("log", "")},
            )
        _assert_active_window_matches(pfit_rec[1], graph_name, kind="graph")
        unit = _safe_int(pfit_rec[4], 3)
        width_mm = round(_safe_page_units_to_mm(_safe_float(pfit_rec[2]), unit), 3)
        height_mm = round(_safe_page_units_to_mm(_safe_float(pfit_rec[3]), unit), 3)

    # Stage 2: Dedicated round-trip with safe 2-step creation (`label -s -n <name> _;` + `.text$`)
    # and NO pfit2l afterwards, followed immediately by Stage 3 coordinate readback.
    place_lines: list[str] = [
        *build_activate_window_lines(graph_name),
        f'type "{SENTINEL}{fs}PLACE_PAGE{fs}%(page.name$)";',
    ]
    for lbl, tx, ty in resolved_targets:
        place_lines.append(f"layer -s {lbl.layer_index};")
        place_lines.append(f"if (exist({lbl.name}, 16) == 16) {{ label -r {lbl.name}; }}")
        text_esc = escape_labtalk_string(lbl.text)
        place_lines.append(f"label -s -n {lbl.name} _;")
        place_lines.append(f'{lbl.name}.text$ = "{text_esc}";')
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
            f'type "{SENTINEL}{fs}LBLREAD{fs}{lbl.layer_index}{fs}{lbl.name}{fs}'
            f'$({lbl.name}.x){fs}$({lbl.name}.y)";'
        )

    place_script = "\n".join(place_lines) + "\n"
    assert_labtalk_safe(place_script)
    place_res = _run_and_check(
        bound, place_script, capture_log=True, operation="origin_place_labels"
    )
    round_trips += 1

    records = _parse_sentinel_records(str(place_res.get("log") or ""))
    page_rec = next((r for r in records if r and r[0] == "PLACE_PAGE" and len(r) >= 2), None)
    if page_rec is not None:
        _assert_active_window_matches(page_rec[1], graph_name, kind="graph")

    actual_coords: dict[tuple[int, str], tuple[float, float]] = {}
    for rec in records:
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
    target: str | None = None,
) -> MergeGraphsResult:
    """Non-destructively merge multiple graphs with ``+char(10)$+`` delimiter and ``keep:=1``."""
    names = [g.strip() for g in graph_names if g.strip()]
    if len(names) < 2:
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            "origin_merge_graphs requires at least 2 graph names.",
        )

    n_cols = cols if cols is not None else math.ceil(len(names) / max(1, rows))
    try:
        graphs_expr = build_merge_graph_list(names)
    except ValueError as exc:
        raise OriginMCPError(ErrorCode.INVALID_REQUEST, str(exc)) from exc

    bound = client.for_target(target)

    keep_flag = 1 if keep_sources else 0
    fs = FIELD_SEP
    lines: list[str] = []
    if folder:
        lines.extend(build_ensure_folder_lines(folder))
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
        f'type "{SENTINEL}{fs}MERGED{fs}%(page.name$){fs}%(page.longname$){fs}%(__mfp$){fs}'
        f'$(page.width){fs}$(page.height){fs}$(page.unit){fs}$(page.nlayers)";'
    )

    script = "\n".join(lines) + "\n"
    assert_labtalk_safe(script)
    res = _run_and_check(bound, script, capture_log=True, operation="origin_merge_graphs")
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
        width_mm=round(_safe_page_units_to_mm(_safe_float(merged_rec[4]), unit), 3),
        height_mm=round(_safe_page_units_to_mm(_safe_float(merged_rec[5]), unit), 3),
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
    preview_cache_dir: Path | None = None,
    target: str | None = None,
) -> RenderPreviewResult:
    """Activate graph, export PNG preview to a local path, and return dimensions."""
    if max_width_px <= 0:
        raise OriginMCPError(ErrorCode.INVALID_REQUEST, "max_width_px must be > 0.")

    bound = client.for_target(target)
    using_default_cache = output_path is None
    if output_path is not None:
        dest_path = (
            to_local_path(output_path)
            if (is_windows() or is_windows_path(output_path))
            else Path(output_path)
        )
    else:
        preview_dir = preview_cache_dir if preview_cache_dir is not None else default_preview_dir()
        preview_dir.mkdir(parents=True, exist_ok=True)
        safe_name = _safe_filename(f"{graph_name}_{uuid.uuid4().hex[:8]}.png", default_ext="png")
        dest_path = preview_dir / safe_name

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
        res = _run_and_check(
            bound, script, capture_log=True, read_only=True, operation="origin_render_preview"
        )
        actual_graph, width_mm, height_mm = _extract_export_meta(str(res.get("log") or ""))
        _assert_active_window_matches(actual_graph, graph_name, kind="graph")

        exported_file = staged_dir.wsl_path / f"{stem}.png"
        if not exported_file.is_file():
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                f"Origin did not write preview PNG at expected path: {exported_file}",
                details={"graph_name": graph_name, "staged_path": str(exported_file)},
            )
        shutil.copy2(exported_file, dest_path)

    if using_default_cache:
        _prune_preview_dir(dest_path.parent)

    pixel_w, pixel_h = read_png_dimensions(dest_path)

    return RenderPreviewResult(
        graph_name=actual_graph,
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
    target: str | None = None,
) -> ExportFigureResult:
    """Export final publication figure (default PNG-only; PDF only when explicitly requested)."""
    if fmt == "png" and dpi <= 0:
        raise OriginMCPError(ErrorCode.INVALID_REQUEST, "dpi must be positive for PNG export.")

    dest_path = (
        to_local_path(output_path)
        if (is_windows() or is_windows_path(output_path))
        else Path(output_path)
    )
    if dest_path.suffix and dest_path.suffix.lower() != f".{fmt}":
        raise OriginMCPError(
            ErrorCode.INVALID_REQUEST,
            (
                f"Output path extension '{dest_path.suffix}' does not match requested "
                f"format '{fmt}'."
            ),
            details={"output_path": output_path, "format": fmt},
            hint=(
                f"Use a '.{fmt}' output path or pass fmt='{dest_path.suffix.lstrip('.').lower()}'."
            ),
        )

    # Pin ONE resolved Origin PID across both dim_script and expGraph round-trips.
    bound = client.for_target(target)
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    # Read physical page width first so PNG export hits exact physical DPI pixel dimensions.
    fs = FIELD_SEP
    dim_script = (
        "\n".join(build_activate_window_lines(graph_name))
        + "\n"
        + f'type "{SENTINEL}{fs}EXPORT{fs}%(page.name$){fs}$(page.width){fs}'
        + f'$(page.height){fs}$(page.unit)";\n'
    )
    dim_res = _run_and_check(
        bound, dim_script, capture_log=True, read_only=True, operation="origin_export_figure(size)"
    )
    actual_graph, width_mm, height_mm = _extract_export_meta(str(dim_res.get("log") or ""))
    _assert_active_window_matches(actual_graph, graph_name, kind="graph")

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
        exp_res = _run_and_check(
            bound, script, capture_log=True, read_only=True, operation="origin_export_figure"
        )
        exp_graph, exp_w_mm, exp_h_mm = _extract_export_meta(str(exp_res.get("log") or ""))
        _assert_active_window_matches(exp_graph, graph_name, kind="graph")

        exported_file = staged_dir.wsl_path / f"{stem}.{fmt}"
        if not exported_file.is_file():
            raise OriginMCPError(
                ErrorCode.PATH_STAGING_ERROR,
                f"Origin did not write exported {fmt.upper()} file at: {exported_file}",
                details={"graph_name": graph_name, "staged_path": str(exported_file)},
            )
        shutil.copy2(exported_file, dest_path)

    if exp_w_mm > 0 and exp_h_mm > 0:
        width_mm, height_mm = exp_w_mm, exp_h_mm

    pixel_w: int | None = None
    pixel_h: int | None = None
    if fmt == "png":
        pixel_w, pixel_h = read_png_dimensions(dest_path)

    return ExportFigureResult(
        graph_name=exp_graph,
        output_path=str(dest_path),
        format=fmt,
        dpi=dpi if fmt == "png" else None,
        width_mm=width_mm,
        height_mm=height_mm,
        pixel_width=pixel_w,
        pixel_height=pixel_h,
    )


def _extract_export_meta(log_text: str) -> tuple[str, float, float]:
    for rec in _parse_sentinel_records(log_text):
        if rec and rec[0] == "EXPORT" and len(rec) >= 5:
            unit = _safe_int(rec[4], 3)
            w_mm = round(_safe_page_units_to_mm(_safe_float(rec[2]), unit), 3)
            h_mm = round(_safe_page_units_to_mm(_safe_float(rec[3]), unit), 3)
            return rec[1], w_mm, h_mm
    return "", 0.0, 0.0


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
    target: str | None = None,
) -> RunLabTalkResult:
    """Escape hatch to run LabTalk with pre-flight static syntax guard and UI-block detection."""
    if not allow_unsafe:
        assert_labtalk_safe(script)

    bound = client.for_target(target)
    res = bound.run_labtalk(script, capture_log=capture_log, timeout=timeout_s)
    if not res.get("ok", True):
        raise OriginMCPError(
            ErrorCode.LABTALK_RUNTIME_ERROR,
            "LabTalk aborted. Earlier commands may have executed.",
            details=res,
            hint="Check the partial log and current graph or worksheet before retrying.",
        )
    return RunLabTalkResult(
        ok=True,
        log=str(res.get("log") or ""),
        elapsed_ms=float(res.get("elapsed_ms", 0.0)),
        active_window=str(res.get("active_window") or ""),
        static_guard_bypassed=allow_unsafe,
    )
