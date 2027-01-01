# Structured plot composition, styling, and inspection

`origin_compose_figure` accepts an optional per-series `plot_kind`: `line` (200), `scatter` (201), `line_symbol` (202), `column` (203), `bar` (215), `area` (204), `histogram` (219), `box` (206), or pre-binned `polar_bar` (230). If omitted, a recognized graph template (`line`, `scatter`, `linesymb`, `column`, `bar`, `area`, `hist`, `box`, `PolarThetaRBar`) selects its kind; the default `origin` remains `line`. Mixed XY graphs can explicitly select kinds per series. For XY and `polar_bar` plots, the tool binds X and Y explicitly and checks the actual native plot ID (`native_plot_type`) and indexed ranges (`x_range`, `y_range`, samples). For univariate `histogram` and `box` plots, it binds single-column `iy:=[Book]1!y_col` (compatible with both X- and Y-designated columns) via indexed Y readback and rejects `expected_x_*` assertions.

For pre-binned `polar_bar` rose charts, `LayerComposeSpec.polar` explicitly sets polar zero (`angular_zero_deg`, default `0` at `+x`) and angular direction (`angular_direction`: `ccw` / `cw`) via `layer -z`, plots pre-binned sector values without re-binning, optionally overlays a closed constant-radius `reference_circle` via a hidden helper workbook, applies explicit angular and radial scales after all plots, and verifies sector, scale (`layer_scales`), and reference-circle (`reference_circles`) readback—surfacing `DATA_BINDING_MISMATCH` or `warnings` whenever readback is incomplete or adjusted. Because `PolarThetaRBar` is template-driven (`plot:=230`), Origin's `get %C -pt` readback may report either `230` or `203` for `polar_bar` (both are accepted while cartesian/univariate kinds enforce a single exact native ID), and because Origin LabTalk does not expose a readable property for `layer -z` polar zero/direction, `origin_compose_figure` emits an explicit warning recommending visual check via `origin_render_preview`. Multi-layer polar or mixed polar+cartesian figures are rejected with `INVALID_REQUEST` (compose separately and combine via `origin_merge_graphs`). In `origin_style_layers`, set `polar=True` on polar layers to leave `x2`/`y2` spines untouched and emit only explicitly supplied angular (`x_*`) and radial (`y_*`) tick/label settings; bar/column/sector series styling uses Origin's documented `-pfb` (fill), `-pbc` (border), `-vg` (gap), `-c`, `-w`, `-d`, and `-z` switches.

Specialized matrix, XYZ, pie, violin, radar, and modifier-driven plots should use guarded `origin_run_labtalk` and `origin_inspect_graph`; known incompatible templates are rejected without creating a plot.

Example layer payload (two plots can share the Y column):

```json
{"layer_index":1,"left_mm":15,"top_mm":10,"width_mm":80,"height_mm":50,"plots":[{"book_short_name":"Samples","x_col":"A","y_col":"B","plot_kind":"line"},{"book_short_name":"Samples","x_col":"C","y_col":"B","plot_kind":"scatter"}]}
```

Readback also distinguishes XY, raw Y, XYZ, and actual/virtual matrix sources. Matrices expose dimensions and three values, XYZ plots include source Z range and sample Z values. 3D geometry/axes are available; unsupported 2D-specific tick/label properties are null with explicit warnings and `complete=false`. Sample-read errors return partial inspection with clear warnings, not invented measurements. Native type is read even on partial samples. Project listing internally pages the Origin capture and requires terminal/count records, returning true total counts or an explicit error rather than silently omitting workbooks.

Failed tool envelopes now also set standard MCP `isError=true`. After a creation error, inspect returned `graph_name`/`active_window` and completed bindings before retrying; no automatic deletion of existing pages. Reference-circle workbooks are hidden at creation. Composed circles report `helper_book_short_name`, and errors report `reference_circle_workbooks` when Origin returned a helper name. `origin_import_table` disables filename-based auto-rename, specifies a unique short name for valid ASCII identifiers (Origin length limit and collision enumeration apply), and returns actual name and column designations. A long/non-identifier desired name is retained as the long name with Origin's actual short name returned.

On polar layers, specify `"none"` to turn off a major or minor tick direction. Omitting the direction or passing `null` preserves it. `layer_scales[].is_polar` describes the composition request; numeric scales are read from Origin.

## Heatmaps and colormaps

In `origin_compose_figure`, use `heatmap` on a dedicated layer with the default `origin`
template. Origin binds the selected worksheet as a native type-105 virtual matrix. Use a
worksheet containing the Z grid, with columns along X and rows along Y. The one-based
`sheet_index` defaults to 1. Other Cartesian panels can use separate layers in the same
figure. The binding readback includes the actual VM, backing sheet, dimensions, and
three cell samples. Edit the backing worksheet in place to update the grid.

```json
{"layer_index":1,"left_mm":15,"top_mm":8,"width_mm":33,"height_mm":22,"heatmap":{"book_short_name":"GridBook","sheet_index":1}}
```

In `origin_style_layers`, specify both the layer and the one-based plot index.
`layer.cmap` applies to the layer's single colormap, so the requested plot must have
native type 105 and be the only colormap plot on that layer. Existing XY plots may
share the layer. A layer entry with `colormap` applies only the axis styles you supply.
Use `origin_inspect_graph` to confirm the indices.

```json
{"graph_name":"Graph1","layers":[{"layer_index":1,"colormap":{"plot_index":1,"diverging_stops":["#2166AC","#FFFFFF","#B2182B"],"zmin":-3,"zmax":3,"num_major_levels":16,"num_minor_levels":0}}]}
```

- Pass `palette` in place of `diverging_stops` to load a `.pal` by name or absolute
  Windows path. The tool checks the target instance's User Files Folder first and
  then its installation directory, under `Palettes` in each. The file must be visible
  to the MCP client and Origin.
- Three stops generate a 1052-byte RIFF PAL in the target User Files Folder under
  `Palettes`. Files with identical bytes reuse the same path. `midpoint` defaults
  to 0.5 and is rounded to the nearest interior palette entry.
- Set either Z bound, both bounds, or the level counts independently.
  Origin can rebuild the color table when the number of levels changes. Include
  the palette in the same call to reapply its colors to the new levels.
  The result echoes Origin's readback in `colormap_applied`. A readback error may
  follow an applied edit. Check the returned layer and graph before retrying.
  Palette preflight binds the edit to the open project and the native IDs of the
  targeted graph, layers, and plots. If an object is replaced or moves to a
  different index during preflight, inspect the current targets and retry.

## Canvas size

Pass `page_size` to `origin_style_layers` to resize a 2D canvas. Omit `layers` for a
resize-only call. The tool temporarily fixes the layers in millimeters and unlocks
the page aspect ratio. It restores the prior layer units, scale modes, and page
settings, then verifies the rounded canvas size, layer boxes, and fonts. The result
reports changes to `XB`, `YL`, and `Legend` and warns when their boxes extend beyond
the canvas. Reduce layer sizes or adjust title placement separately when the new
canvas clips content. Preview the result before export.

If a resize is interrupted, Origin can retain a width or height write. The
error reports the observed canvas state and whether the temporary settings
were restored. If the Bridge was unreachable during recovery, retry with the
same graph in the same open project, using its current name. The retry uses
native IDs to find the original graph and layers before taking a new snapshot.
If an original layer is missing or its settings conflict with the snapshot,
the tool reports the pending layers and the settings it could restore.
`canvas_change: "not_started"` means the current call made no canvas size
writes, even if the observed dimensions already match the request.

If the only unresolved entries are verified missing layers, the error includes
`missing_layer_uids` and `resize_recovery_confirmation`. Ask the user to
confirm in chat that recovery for those layers can be abandoned. Then retry
`origin_style_layers` for the same graph in the same open project with the
requested dimensions and copy the returned value into
`page_size.abandon_missing_recovery`. The tool rechecks the recovery record and
the missing layers before proceeding. A successful response reports
`abandoned_layer_uids` and the final canvas dimensions.

Leave the confirmation field out for ordinary retries. If the confirmation
is rejected, inspect the graph and request a fresh recovery report before
asking again. Recovery records stay pending when the page or surviving layers
have unresolved settings or their state cannot be verified. Closing the project
clears its temporary recovery records. A combined edit reports the independent
colormap and canvas verification outcomes when either phase fails.

```json
{"graph_name":"Graph1","page_size":{"width_mm":50,"height_mm":33}}
```

The inspection field for the native LabTalk `get -z` value is `style.symbol_size_raw`.
Consumers of the v0.5.1 `style.symbol_size_pt` result should migrate to the raw integer.
The `symbol_size_pt` style and composition inputs retain their existing schema.
These changes use the existing Bridge RPCs. An installed, healthy Bridge 0.5.0 or
0.5.1 can stay in place.

Run the offline suite with `uv run pytest -q`. For live checks of indexed plots and project paging, run `uv run pytest tests/e2e_origin_live.py --run-live-origin -k indexed_native_types_and_paging`. For the rose, horizontal bar, histogram, and box live check, set `ORIGIN_MCP_LIVE_TARGET=pid:<scratch_pid>` and run `uv run pytest tests/e2e_origin_live.py --run-live-origin -k structured_plots_and_polar_rose`. Use an untitled scratch project and inspect the rose PNG to confirm angular orientation and appearance.
