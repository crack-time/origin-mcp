# Native XY composition and graph inspection

`origin_compose_figure` accepts an optional per-series `plot_kind`: `line`, `scatter`, `line_symbol`, `column`, `bar`, or `area`. If omitted, a recognized graph template selects its kind; the default `origin` remains line. A mixed graph can explicitly select kinds for different plots. The tool checks the actual native plot ID and the **indexed** X/Y worksheet ranges (including same-Y/different-X). It returns `native_plot_type`, `requested_plot_kind`, `x_range`, `y_range`, and readback samples. Unknown values are null, not fabricated zeroes. Specialized polar, matrix, XYZ, histogram, box, pie, and modifier-driven plots should use guarded `origin_run_labtalk` and `origin_inspect_graph`; known incompatible templates are rejected by the XY composer without creating a plot. Origin native IDs can represent multiple visual variants, so these six kinds are the intentionally limited typed contract.

Example layer payload (two plots can share the Y column):

```json
{"layer_index":1,"left_mm":15,"top_mm":10,"width_mm":80,"height_mm":50,"plots":[{"book_short_name":"Samples","x_col":"A","y_col":"B","plot_kind":"line"},{"book_short_name":"Samples","x_col":"C","y_col":"B","plot_kind":"scatter"}]}
```

Readback also distinguishes XY, raw Y, XYZ, and actual/virtual matrix sources. Matrices expose dimensions and three values, XYZ plots include source Z range and sample Z values. 3D geometry/axes are available; unsupported 2D-specific tick/label properties are null with explicit warnings and `complete=false`. Sample-read errors return partial inspection with clear warnings, not invented measurements. Native type is read even on partial samples. Project listing internally pages the Origin capture and requires terminal/count records, returning true total counts or an explicit error rather than silently omitting workbooks.

Failed tool envelopes now also set standard MCP `isError=true`. After a creation error, inspect returned `graph_name`/`active_window` and completed bindings before retrying; no automatic deletion of existing pages. `origin_import_table` disables filename-based auto-rename, specifies a unique short name for valid ASCII identifiers (Origin length limit and collision enumeration apply), and returns actual name and column designations. A long/non-identifier desired name is retained as the long name with Origin's actual short name returned.

Validation: `uv run pytest -q`; live opt-in: `uv run pytest tests/e2e_origin_live.py --run-live-origin -k indexed_native_types_and_paging`. The live cases (including `virtual_and_real_matrix_inspection`) create uniquely named synthetic test folders and does not save the original project. For live artwork from specialized types, preview/visual verification is still necessary; normal tool success does not guarantee meaningful style or filled pixels.
