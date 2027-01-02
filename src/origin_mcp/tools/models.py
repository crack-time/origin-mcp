"""Pydantic v2 request/response models for all 12 Origin MCP tools."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, field_validator, model_validator

from origin_mcp.labtalk import (
    UNIVARIATE_PLOT_KINDS,
    CornerTickCheckResult,
    TickDirection,
)
from origin_mcp.labtalk import AngularDirection as AngularDirection
from origin_mcp.labtalk import LineStyle as LineStyle
from origin_mcp.labtalk import PlotKind as PlotKind

ColumnDesignation = Literal["X", "Y", "Z", "YErr", "XErr", "Label", "Disregard"]
AxisSide = Literal["bottom", "top"]
MergeDirection = Literal["horz", "vert"]
PfitMargin = Literal["tight", "border"]
ExportFormat = Literal["png", "pdf"]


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
    protocol_version: int | None = None
    connection_verified: bool = False
    compatible: bool | None = None
    project_verified: bool = False
    error: dict[str, Any] | None = None
    status_error: dict[str, Any] | None = None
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
    selected_project_path: str | None = None
    pruned_stale_details: list[dict[str, Any]] = Field(default_factory=list)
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
    symbol_size_raw: int | None = Field(default=None, description="Native LabTalk get -z value")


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
    requested_plot_kind: PlotKind | Literal["heatmap"] | None = None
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


class PolarReferenceCircleSpec(BaseModel):
    """Constant-radius reference circle overlaid on a polar layer."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    radius: float = Field(gt=0, description="Constant radial value for the reference circle")
    color_hex: str = Field(default="#666666", description="Hex RGB line color")
    width_pt: float = Field(default=0.8, gt=0, description="Reference circle line width in pt")
    line_style: LineStyle = Field(default="dash", description="Reference circle line style")
    n_points: int = Field(
        default=361,
        ge=36,
        le=3600,
        description="Angular sample count (closed at angular_to)",
    )


class PolarAxisSpec(BaseModel):
    """Polar angular and radial axis configuration for pre-binned polar bar / rose charts."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    angular_from: float = Field(default=0.0, description="Angular axis start (degrees)")
    angular_to: float = Field(default=360.0, description="Angular axis end (degrees)")
    angular_inc: float | None = Field(
        default=None, gt=0, description="Angular major tick interval (degrees)"
    )
    angular_zero_deg: float = Field(
        default=0.0,
        ge=-360.0,
        le=360.0,
        description="Polar zero-degree start angle in degrees (0 = +x / 3 o'clock, 90 = +y)",
    )
    angular_direction: AngularDirection = Field(
        default="ccw",
        description="Angular direction: 'ccw' (counterclockwise) or 'cw' (clockwise)",
    )
    radial_from: float | None = Field(default=None, description="Radial axis lower bound")
    radial_to: float | None = Field(default=None, description="Radial axis upper bound")
    radial_inc: float | None = Field(default=None, gt=0, description="Radial major tick interval")
    reference_circle: PolarReferenceCircleSpec | None = Field(
        default=None,
        description="Optional constant-radius reference circle overlaid on the polar layer",
    )

    @field_validator("angular_direction", mode="before")
    @classmethod
    def _normalize_direction(cls, value: Any) -> Any:
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered == "counterclockwise":
                return "ccw"
            if lowered == "clockwise":
                return "cw"
            return lowered
        return value

    @model_validator(mode="after")
    def _validate_bounds(self) -> PolarAxisSpec:
        if self.angular_to <= self.angular_from:
            raise ValueError("angular_to must be strictly greater than angular_from.")
        if (
            self.radial_from is not None
            and self.radial_to is not None
            and self.radial_to <= self.radial_from
        ):
            raise ValueError("radial_to must be strictly greater than radial_from.")
        return self


class PlotBindingSpec(BaseModel):
    """Dataset plotted into a layer, with optional inline styling and readback assertions."""

    model_config = ConfigDict(extra="forbid")

    book_short_name: str = Field(min_length=1)
    y_col: str = Field(min_length=1, description="Column letter (e.g. 'B') or 1-based index")
    x_col: str = Field(default="A", min_length=1)
    plot_kind: PlotKind | None = Field(
        default=None,
        description=(
            "Native Origin plot kind: 'line' (200), 'scatter' (201), 'line_symbol' (202), "
            "'column' (203), 'area' (204), 'box' (206), 'bar' (215), 'histogram' (219), "
            "or 'polar_bar' (230). Omit to infer from a recognized template or default to line."
        ),
    )
    color_hex: str | None = Field(default=None, description="Hex RGB color, e.g. '#1A73E8'")
    fill_color_hex: str | None = Field(
        default=None, description="Fill hex RGB color for bar/column/area/polar_bar (-pfb)"
    )
    border_color_hex: str | None = Field(
        default=None, description="Border hex RGB color for bar/column/polar_bar (-pbc)"
    )
    width_pt: FiniteFloat | None = Field(
        default=None, gt=0, description="Line or border width in pt"
    )
    line_style: LineStyle | None = Field(
        default=None,
        description="Line style: solid, dash, dot, dash_dot, dash_dot_dot, short_dash",
    )
    bar_gap_pct: FiniteFloat | None = Field(
        default=None, ge=0, lt=100, description="Bar/column/sector gap percentage in [0, 100)"
    )
    symbol_size_pt: FiniteFloat | None = Field(
        default=None, gt=0, description="Symbol size in pt for scatter/line_symbol"
    )
    expected_x_first: float | None = None
    expected_x_mid: float | None = None
    expected_y_mid: float | None = None
    expected_x_last: float | None = None
    tolerance: float = Field(default=1e-4, gt=0)

    @model_validator(mode="after")
    def _validate_univariate_assertions(self) -> PlotBindingSpec:
        if self.plot_kind in UNIVARIATE_PLOT_KINDS and any(
            v is not None
            for v in (self.expected_x_first, self.expected_x_mid, self.expected_x_last)
        ):
            raise ValueError(
                f"Univariate plot_kind '{self.plot_kind}' has no X column; "
                "expected_x_first/expected_x_mid/expected_x_last are not supported."
            )
        return self


class HeatmapBindingSpec(BaseModel):
    """Bind the populated grid of a workbook sheet as a virtual-matrix heatmap."""

    model_config = ConfigDict(extra="forbid")

    book_short_name: str
    sheet_index: int = Field(default=1, ge=1)


class LayerComposeSpec(BaseModel):
    """Physical geometry (mm), datasets, and optional polar axis config for one layer."""

    model_config = ConfigDict(extra="forbid")

    layer_index: int = Field(ge=1)
    left_mm: float
    top_mm: float
    width_mm: float = Field(gt=0)
    height_mm: float = Field(gt=0)
    plots: list[PlotBindingSpec] = Field(default_factory=list)
    heatmap: HeatmapBindingSpec | None = None
    polar: PolarAxisSpec | None = Field(
        default=None,
        description="Optional polar angular/radial scale and reference-circle settings",
    )

    @model_validator(mode="after")
    def _validate_heatmap_layer(self) -> LayerComposeSpec:
        if self.heatmap and (self.plots or self.polar):
            raise ValueError("A composed heatmap requires its own layer.")
        return self


class LayerScaleInfo(BaseModel):
    """Verified axis scale readback for a composed layer (angular/radial on polar layers)."""

    model_config = ConfigDict(extra="forbid")

    layer_index: int
    x_from: float
    x_to: float
    x_inc: float
    y_from: float
    y_to: float
    y_inc: float
    x_reverse: int = 0
    is_polar: bool = Field(default=False, description="Whether composition requested a polar layer")


class ReferenceCircleInfo(BaseModel):
    """Verified readback for a constant-radius reference circle on a polar layer."""

    model_config = ConfigDict(extra="forbid")

    layer_index: int
    plot_index: int
    helper_book_short_name: str
    n_points: int
    angular_first: float
    angular_last: float
    radius_first: float
    radius_mid: float
    radius_last: float
    native_plot_type: int


class ComposeFigureResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    short_name: str
    long_name: str
    folder: str
    nlayers: int
    width_mm: float
    height_mm: float
    verified_bindings: list[PlottedDatasetInfo] = Field(default_factory=list)
    layer_scales: list[LayerScaleInfo] = Field(default_factory=list)
    reference_circles: list[ReferenceCircleInfo] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 7. origin_style_layers
# ---------------------------------------------------------------------------


class CurveStyleSpec(BaseModel):
    """Publication style for one curve or bar/column/sector series in a layer."""

    model_config = ConfigDict(extra="forbid")

    plot_index: int = Field(ge=1)
    color_hex: str | None = Field(default=None, description="Hex RGB color, e.g. '#1A73E8'")
    fill_color_hex: str | None = Field(
        default=None, description="Fill hex RGB color for bar/column/area/polar_bar (-pfb)"
    )
    border_color_hex: str | None = Field(
        default=None, description="Border hex RGB color for bar/column/polar_bar (-pbc)"
    )
    width_pt: FiniteFloat | None = Field(
        default=None, gt=0, description="Line width in pt, e.g. 1.05"
    )
    line_style: LineStyle | None = Field(
        default=None,
        description="Line style: solid, dash, dot, dash_dot, dash_dot_dot, short_dash",
    )
    bar_gap_pct: FiniteFloat | None = Field(
        default=None, ge=0, lt=100, description="Bar/column/sector gap percentage in [0, 100)"
    )
    symbol_size_pt: FiniteFloat | None = Field(
        default=None, gt=0, description="Symbol size in pt for scatter/line_symbol"
    )


class ColormapSpec(BaseModel):
    """Apply a palette and/or Z levels to the single colormap plot of a heatmap layer."""

    model_config = ConfigDict(extra="forbid")

    plot_index: int = Field(ge=1, description="One-based index of the native type-105 heatmap")
    palette: str | None = Field(default=None, min_length=1, description="PAL name or full path")
    diverging_stops: tuple[str, str, str] | None = None
    midpoint: FiniteFloat = Field(default=0.5, gt=0, lt=1)
    zmin: FiniteFloat | None = None
    zmax: FiniteFloat | None = None
    num_major_levels: int | None = Field(default=None, ge=1)
    num_minor_levels: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _validate_changes(self) -> ColormapSpec:
        if self.palette is not None and self.diverging_stops is not None:
            raise ValueError("Specify either palette or diverging_stops.")
        if self.diverging_stops is None and "midpoint" in self.model_fields_set:
            raise ValueError("midpoint requires diverging_stops.")
        if self.zmin is not None and self.zmax is not None and self.zmin >= self.zmax:
            raise ValueError("zmin must be less than zmax.")
        if all(
            value is None
            for value in (
                self.palette,
                self.diverging_stops,
                self.zmin,
                self.zmax,
                self.num_major_levels,
                self.num_minor_levels,
            )
        ):
            raise ValueError("Provide a palette, diverging stops, a Z bound or a level count.")
        return self


class PageResizeSpec(BaseModel):
    """Resize the canvas in millimeters with graph layers fixed during the resize."""

    model_config = ConfigDict(extra="forbid")

    width_mm: FiniteFloat = Field(gt=0)
    height_mm: FiniteFloat = Field(gt=0)
    abandon_missing_recovery: str | None = Field(
        default=None,
        max_length=12000,
        pattern=r"^[1-9][0-9]{0,9}:[1-9][0-9]{0,13}:[1-9][0-9]{0,9}(,[1-9][0-9]{0,9})*$",
        description=(
            "Copy resize_recovery_confirmation from the blocked resize after the user "
            "confirms abandoning recovery for the listed deleted layers."
        ),
    )


class LabelDriftWarning(BaseModel):
    model_config = ConfigDict(extra="forbid")

    layer_index: int
    name: str
    changes: dict[str, tuple[float, float]]


class LayerStyleSpec(BaseModel):
    """Declarative publication styling for a single layer (cartesian or polar).

    On polar layers (``polar=True``), X controls the angular axis and Y controls the radial
    axis; per-axis overrides (``x_*`` / ``y_*``) keep angular and radial tick/label styling
    independent and never touch cartesian ``x2``/``y2`` spines.
    Polar styles preserve the layer's geometry units and scale mode. Omitted or null polar
    tick directions and minor tick counts preserve the corresponding settings.
    """

    model_config = ConfigDict(extra="forbid")

    layer_index: int = Field(ge=1)
    box_thickness_pt: float | None = Field(default=0.65, gt=0)
    x_thickness_pt: FiniteFloat | None = Field(default=None, gt=0)
    y_thickness_pt: FiniteFloat | None = Field(default=None, gt=0)
    closed_box: bool = True
    polar: bool = Field(
        default=False,
        description="Set True for polar layers so cartesian x2/y2 spines are not modified",
    )
    x_major_ticks: TickDirection | None = "out"
    x_minor_tick_dir: TickDirection | None = "out"
    y_major_ticks: TickDirection | None = "out"
    y_minor_tick_dir: TickDirection | None = "out"
    tick_length_pt: float | None = Field(default=3.4, gt=0)
    x_tick_length_pt: FiniteFloat | None = Field(default=None, gt=0)
    y_tick_length_pt: FiniteFloat | None = Field(default=None, gt=0)
    minor_tick_length_pt: float | None = Field(default=2.0, gt=0)
    x_minor_tick_length_pt: FiniteFloat | None = Field(default=None, gt=0)
    y_minor_tick_length_pt: FiniteFloat | None = Field(default=None, gt=0)
    x_from: float | None = None
    x_to: float | None = None
    y_from: float | None = None
    y_to: float | None = None
    x_inc: float | None = Field(default=None, gt=0)
    y_inc: float | None = Field(default=None, gt=0)
    x_minor_ticks: int | None = Field(default=1, ge=0)
    y_minor_ticks: int | None = Field(default=1, ge=0)
    x_reverse: bool | None = Field(
        default=None,
        description=(
            "Reverse cartesian X-axis orientation (not polar angular direction; "
            "use PolarAxisSpec.angular_direction for polar CCW/CW)"
        ),
    )
    x_show_labels: bool | None = None
    y_show_labels: bool | None = None
    tick_label_pt: float | None = Field(default=7.5, gt=0)
    x_tick_label_pt: FiniteFloat | None = Field(default=None, gt=0)
    y_tick_label_pt: FiniteFloat | None = Field(default=None, gt=0)
    curves: list[CurveStyleSpec] = Field(default_factory=list)
    colormap: ColormapSpec | None = None
    remove_default_titles: bool = False

    @model_validator(mode="after")
    def _validate_polar_direction(self) -> LayerStyleSpec:
        if self.polar and self.colormap:
            raise ValueError("Colormap styling applies to Cartesian heatmap layers.")
        if self.polar and self.x_reverse is not None:
            raise ValueError(
                "x_reverse applies to Cartesian layers. Use PolarAxisSpec.angular_direction."
            )
        return self


class StyleLayersResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    graph_name: str
    styled_layers: list[int]
    corner_tick_checks: list[CornerTickCheckResult] = Field(default_factory=list)
    page_width_mm: float | None = None
    page_height_mm: float | None = None
    label_drifts: list[LabelDriftWarning] = Field(default_factory=list)
    colormap_applied: dict[int, ColormapInfo] = Field(default_factory=dict)
    abandoned_layer_uids: list[int] = Field(default_factory=list)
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
