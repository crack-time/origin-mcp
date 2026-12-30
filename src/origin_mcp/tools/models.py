"""Pydantic v2 request/response models for all 12 Origin MCP tools."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from origin_mcp.labtalk import CornerTickCheckResult, TickDirection

ColumnDesignation = Literal["X", "Y", "Z", "YErr", "XErr", "Label", "Disregard"]
AxisSide = Literal["bottom", "top"]
MergeDirection = Literal["horz", "vert"]
PfitMargin = Literal["tight", "border"]
ExportFormat = Literal["png", "pdf"]
PlotKind = Literal["line", "scatter", "line_symbol", "column", "bar", "area"]


# ---------------------------------------------------------------------------
# 1. origin_status
# ---------------------------------------------------------------------------


class OriginInstanceSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    instance_id: str
    pid: int
    port: int
    host: str = "127.0.0.1"
    origin_version: str = "unknown"
    bridge_version: str = "0.1.0"
    project_path: str = ""
    project_name: str = "(untitled)"
    active_window: str = ""
    active_folder: str = ""
    visible: bool = True
    ui_healthy: bool = True
    ui_blocked: bool = False
    modal_dialog_title: str | None = None
    queue_depth: int = 0
    uptime_s: float = 0.0
    is_selected: bool = False
    handshake_path: str = ""


class StatusResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connected: bool
    stopped: bool = False
    instance_id: str = ""
    origin_version: str = "unknown"
    project_path: str = ""
    project_name: str = ""
    active_window: str = ""
    active_folder: str = ""
    visible: bool = True
    ui_healthy: bool = True
    ui_blocked: bool = False
    modal_dialog_title: str | None = None
    queue_depth: int = 0
    uptime_s: float = 0.0
    host: str = ""
    port: int = 0
    pid: int = 0
    handshake_path: str = ""
    instance_count: int = 0
    selected_target: str | None = None
    selection_required: bool = False
    instances: list[OriginInstanceSummary] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 2. origin_list_project
# ---------------------------------------------------------------------------


class GraphSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    short_name: str
    long_name: str
    folder: str
    width_mm: float
    height_mm: float
    page_unit: int
    nlayers: int


class WorkbookSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    short_name: str
    long_name: str
    folder: str
    maxrows: int
    ncols: int


class ProjectListing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    graphs: list[GraphSummary] = Field(default_factory=list)
    workbooks: list[WorkbookSummary] = Field(default_factory=list)
    graph_count: int = 0
    workbook_count: int = 0
    complete: bool = True


# ---------------------------------------------------------------------------
# 3. origin_inspect_graph
# ---------------------------------------------------------------------------


class SampledPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    position: Literal["first", "mid", "last"]
    row: int
    x: float | None
    y: float | None
    z: float | None = None


class MatrixSample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    position: Literal["first", "mid", "last"]
    value: float | None
    index: int | None = None
    row: int | None = None
    column: int | None = None


class VirtualMatrixSourceInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vm_name: str
    book_short_name: str | None = None
    sheet_name: str | None = None
    sheet_index: int | None = None
    data_range: str | None = None
    resolved: bool = False


class PlotStyleInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    color_raw: int | None = None
    color_hex: str | None = None
    line_width_pt: float | None = None
    line_style: int | None = None
    symbol_shape: int | None = None
    # Raw integer returned by `get __dp -z`; units are not yet confirmed as pt on Origin 2027.
    symbol_size_pt: float | None = None


class ColormapInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    palette_name: str | None = None
    palette_exists: bool | None = None
    zmin: float | None = None
    zmax: float | None = None
    num_major_levels: int | None = None
    num_minor_levels: int | None = None


class BoundingBox(BaseModel):
    model_config = ConfigDict(extra="forbid")

    left: float | None = None
    top: float | None = None
    width: float | None = None
    height: float | None = None
    unit: str = "mm"


class PlottedDatasetInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    layer_index: int
    plot_index: int
    x_dataset: str
    y_dataset: str
    book_short_name: str
    x_col: str
    y_col: str
    n_points: int
    samples: list[SampledPoint] = Field(default_factory=list)
    native_plot_type: int | None = None
    requested_plot_kind: PlotKind | None = None
    x_range: str | None = None
    y_range: str | None = None
    z_range: str | None = None
    source_range: str | None = None
    data_kind: Literal["xy", "y", "xyz", "matrix", "unknown"] = "xy"
    sample_readback_complete: bool = True
    matrix_rows: int | None = None
    matrix_columns: int | None = None
    matrix_samples: list[MatrixSample] = Field(default_factory=list)
    vm_source: VirtualMatrixSourceInfo | None = None
    style: PlotStyleInfo | None = None


class GraphLabelInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    layer_index: int
    name: str
    x: float
    y: float
    fsize: float
    rotate: float
    attach: int
    text: str | None = None
    font_index: int | None = None
    background: int | None = None
    frame_visible: bool | None = None
    bbox: BoundingBox | None = None
    out_of_bounds: bool = False
    bounds_reason: str | None = None


class LayerInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")

    layer_index: int
    left_mm: float
    top_mm: float
    width_mm: float
    height_mm: float
    fixed: int
    x_from: float
    x_to: float
    y_from: float
    y_to: float
    x_inc: float
    y_inc: float
    x_minor_ticks: int
    y_minor_ticks: int
    x_ticks: int
    y_ticks: int
    x_tick_length_pt: float | None
    x_mtick_length_pt: float | None
    y_tick_length_pt: float | None
    y_mtick_length_pt: float | None
    x_show_labels: int | None
    y_show_labels: int | None
    x_label_pt: float | None
    y_label_pt: float | None
    is_3d: bool = False
    is_3d_gl: bool = False
    z_from: float | None = None
    z_to: float | None = None
    z_inc: float | None = None
    colormap: ColormapInfo | None = None


class GraphInspection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    short_name: str
    long_name: str
    folder: str
    width_mm: float
    height_mm: float
    page_unit: int
    nlayers: int
    layers: list[LayerInfo] = Field(default_factory=list)
    datasets: list[PlottedDatasetInfo] = Field(default_factory=list)
    labels: list[GraphLabelInfo] = Field(default_factory=list)
    complete: bool = True
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 4. origin_import_table
# ---------------------------------------------------------------------------


class ColumnSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    letter: str
    long_name: str = ""
    units: str = ""
    comments: str = ""
    designation: ColumnDesignation | None = None


class ImportTableResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    short_name: str
    long_name: str
    folder: str
    sheet_name: str = ""
    sheet_index: int = 1
    sheet_count: int = 1
    rows: int
    cols: int
    columns: list[ColumnSummary] = Field(default_factory=list)
    sample_points: list[SampledPoint] = Field(default_factory=list)
    source_path: str


# ---------------------------------------------------------------------------
# 5. origin_edit_worksheet
# ---------------------------------------------------------------------------


class DerivedColumnSpec(BaseModel):
    """Create a new derived column via formula without mutating source columns."""

    model_config = ConfigDict(extra="forbid")

    formula: str = Field(min_length=1, description="LabTalk column formula, e.g. 'col(A) * 1000'")
    long_name: str | None = None
    units: str | None = None
    comments: str | None = None
    designation: ColumnDesignation = "Y"


class ColumnMetadataSpec(BaseModel):
    """Update metadata or X/Y designation on an existing column (1-based index or letter)."""

    model_config = ConfigDict(extra="forbid")

    column: int | str = Field(description="1-based column index or column letter (e.g. 1 or 'A')")
    long_name: str | None = None
    units: str | None = None
    comments: str | None = None
    designation: ColumnDesignation | None = None


class RowRangeSpec(BaseModel):
    """1-based inclusive row range deleted across ALL columns atomically."""

    model_config = ConfigDict(extra="forbid")

    start_row: int = Field(ge=1)
    end_row: int = Field(ge=1)

    @model_validator(mode="after")
    def _check_bounds(self) -> RowRangeSpec:
        if self.end_row < self.start_row:
            raise ValueError("end_row must be >= start_row.")
        return self


TailPolicy = Literal["clear_target_cols", "preserve_tail"]


class WriteColumnSpec(BaseModel):
    """Write cell values in-place into an existing worksheet column (preserves curve refs)."""

    model_config = ConfigDict(extra="forbid")

    column: int | str = Field(
        description="Target 1-based column index or column letter (e.g. 1 or 'A')."
    )
    values: list[float | int | str | None] = Field(
        min_length=1,
        description=(
            "Ordered cell values written starting at start_row "
            "(None or NaN writes a missing cell; ±inf is rejected)."
        ),
    )
    long_name: str | None = None
    units: str | None = None
    comments: str | None = None
    designation: ColumnDesignation | None = None

    @field_validator("column", mode="before")
    @classmethod
    def _reject_bool_column(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("column cannot be a boolean; pass a 1-based index or column letter.")
        return value

    @field_validator("values", mode="before")
    @classmethod
    def _reject_bool_values(cls, value: Any) -> Any:
        if isinstance(value, list):
            for i, item in enumerate(value):
                if isinstance(item, bool):
                    raise ValueError(
                        f"Boolean value at index {i} is not supported; pass numeric, string, "
                        "or null."
                    )
        return value


class ColumnEndpointSample(BaseModel):
    """First, middle, and last values read back from a written worksheet column."""

    model_config = ConfigDict(extra="forbid")

    index: int
    letter: str
    first: float | str | None = None
    mid: float | str | None = None
    last: float | str | None = None


class EditWorksheetResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    book_name: str
    sheet_index: int
    sheet_name: str = ""
    rows: int
    cols: int
    derived_columns_added: int
    rows_deleted: int
    rows_written: int = 0
    written_range: str | None = None
    endpoint_samples: list[ColumnEndpointSample] = Field(default_factory=list)
    columns: list[ColumnSummary] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 6. origin_compose_figure
# ---------------------------------------------------------------------------


class PlotBindingSpec(BaseModel):
    """Dataset plotted into a layer, with optional numeric readback assertions."""

    model_config = ConfigDict(extra="forbid")

    book_short_name: str = Field(min_length=1)
    y_col: str = Field(min_length=1, description="Column letter (e.g. 'B') or 1-based index")
    x_col: str = Field(default="A", min_length=1)
    plot_kind: PlotKind | None = Field(
        default=None,
        description="Native XY plot kind. Omit to infer a known template or use line. "
        "Specialized error, XYZ, matrix, and polar plots require dedicated LabTalk.",
    )
    expected_x_first: float | None = None
    expected_x_mid: float | None = None
    expected_y_mid: float | None = None
    expected_x_last: float | None = None
    tolerance: float = Field(default=1e-4, gt=0)


class LayerComposeSpec(BaseModel):
    """Physical geometry (mm) and datasets for one layer in a composed figure."""

    model_config = ConfigDict(extra="forbid")

    layer_index: int = Field(ge=1)
    left_mm: float
    top_mm: float
    width_mm: float = Field(gt=0)
    height_mm: float = Field(gt=0)
    plots: list[PlotBindingSpec] = Field(default_factory=list)


class ComposeFigureResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    short_name: str
    long_name: str
    folder: str
    nlayers: int
    width_mm: float
    height_mm: float
    verified_bindings: list[PlottedDatasetInfo] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 7. origin_style_layers
# ---------------------------------------------------------------------------


class CurveStyleSpec(BaseModel):
    """Publication style for one curve in a layer."""

    model_config = ConfigDict(extra="forbid")

    plot_index: int = Field(ge=1)
    color_hex: str | None = Field(default=None, description="Hex RGB color, e.g. '#1A73E8'")
    width_pt: float | None = Field(default=None, gt=0, description="Line width in pt, e.g. 1.05")


class LayerStyleSpec(BaseModel):
    """Declarative publication styling for a single layer."""

    model_config = ConfigDict(extra="forbid")

    layer_index: int = Field(ge=1)
    box_thickness_pt: float | None = Field(default=0.65, gt=0)
    closed_box: bool = True
    x_major_ticks: TickDirection = "out"
    x_minor_tick_dir: TickDirection = "out"
    y_major_ticks: TickDirection = "out"
    y_minor_tick_dir: TickDirection = "out"
    tick_length_pt: float | None = Field(default=3.4, gt=0)
    minor_tick_length_pt: float | None = Field(default=2.0, gt=0)
    x_from: float | None = None
    x_to: float | None = None
    y_from: float | None = None
    y_to: float | None = None
    x_inc: float | None = Field(default=None, gt=0)
    y_inc: float | None = Field(default=None, gt=0)
    x_minor_ticks: int | None = Field(default=1, ge=0)
    y_minor_ticks: int | None = Field(default=1, ge=0)
    x_show_labels: bool | None = None
    y_show_labels: bool | None = None
    tick_label_pt: float | None = Field(default=7.5, gt=0)
    curves: list[CurveStyleSpec] = Field(default_factory=list)
    remove_default_titles: bool = False


class StyleLayersResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    graph_name: str
    styled_layers: list[int]
    corner_tick_checks: list[CornerTickCheckResult] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 8. origin_place_labels
# ---------------------------------------------------------------------------


class LabelSpec(BaseModel):
    """Drift-proof attached label specification.

    Provide either explicit data-coordinate ``y`` OR physical offset ``dy_mm`` (relative to
    ``dy_edge="bottom"`` or ``"top"``), which is automatically converted using that layer's
    physical ``height_mm`` and live ``(y.from, y.to)`` span.
    """

    model_config = ConfigDict(extra="forbid")

    layer_index: int = Field(ge=1)
    name: str = Field(min_length=1, description="Valid LabTalk label identifier, e.g. 'hdrFe'")
    text: str = Field(min_length=1)
    x: float
    y: float | None = None
    dy_mm: float | None = Field(
        default=None,
        description="Physical vertical offset outside box edge in mm (auto-converted to data y)",
    )
    dy_edge: AxisSide = "bottom"
    fsize_pt: float = Field(default=8.5, gt=0)
    rotate_deg: float = 0.0
    attach: int = Field(default=2, ge=0, le=2)

    @model_validator(mode="after")
    def _validate_y_or_dy(self) -> LabelSpec:
        if self.y is None and self.dy_mm is None:
            raise ValueError("LabelSpec requires either 'y' or 'dy_mm'.")
        if self.y is not None and self.dy_mm is not None:
            raise ValueError("Specify either 'y' or 'dy_mm' for LabelSpec, not both.")
        return self


class PlacedLabelVerification(BaseModel):
    model_config = ConfigDict(extra="forbid")

    layer_index: int
    name: str
    target_x: float
    target_y: float
    actual_x: float
    actual_y: float
    dx: float
    dy: float


class PlaceLabelsResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    graph_name: str
    pfit2l_executed: bool
    round_trips: int
    width_mm: float | None = None
    height_mm: float | None = None
    labels: list[PlacedLabelVerification] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 9. origin_merge_graphs
# ---------------------------------------------------------------------------


class MergeGraphsResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    short_name: str
    long_name: str
    folder: str
    source_graphs: list[str]
    keep_sources: bool
    nlayers: int
    width_mm: float
    height_mm: float


# ---------------------------------------------------------------------------
# 10. origin_render_preview & 11. origin_export_figure
# ---------------------------------------------------------------------------


class RenderPreviewResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    graph_name: str
    image_path: str
    width_mm: float
    height_mm: float
    width_cm: float
    height_cm: float
    pixel_width: int
    pixel_height: int


class ExportFigureResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    graph_name: str
    output_path: str
    format: ExportFormat
    dpi: int | None = None
    width_mm: float
    height_mm: float
    pixel_width: int | None = None
    pixel_height: int | None = None


# ---------------------------------------------------------------------------
# 12. origin_run_labtalk
# ---------------------------------------------------------------------------


class RunLabTalkResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    log: str
    elapsed_ms: float
    active_window: str
    static_guard_bypassed: bool = False
