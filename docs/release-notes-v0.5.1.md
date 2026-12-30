# origin-mcp v0.5.1

## Highlights

### 1. Additive `origin_inspect_graph` readback (12-tool surface unchanged)
- **Virtual matrix (`VM`) backing resolution:** Resolves backing workbook short name, sheet name, and range via pure LabTalk `range -wx` / `-wy` / `-wz` (zero bridge upgrade required) into `PlottedDatasetInfo.vm_source` (`VirtualMatrixSourceInfo`), backfilling `book_short_name` while keeping `source_range` verbatim. Marks `resolved=True` only when both workbook (non-`??`) and sheet name are confirmed.
- **Colormap readback (`LayerInfo.colormap`):** Reads `layer.cmap.palette$`, `zmin`, `zmax`, `numMajorLevels`, and `numMinorLevels` strictly on plot types live-verified on OriginPro 2027 (`105` heatmap, `220` image, `226` VM contour, `242` 3D colormap surface, and `243` XYZ contour). Unprobed plot types and non-colormap XY layers are excluded from inline reads so unsupported properties cannot abort inspection. `palette_exists` stays `None` when not checked on disk.
- **Curve style readback (`PlottedDatasetInfo.style`):** Batches `get __dp -c`, `-w`, `-d`, `-k`, and `-z` into the existing per-plot follow-up script. Decodes Origin's `0x01BBGGRR` RGB integer format (`0x01000000 <= color_raw <= 0x01FFFFFF`) to `#RRGGBB` (leaving legacy indexed colors as `None`), converts `-w` from `1/500 pt` to `line_width_pt`, and documents `symbol_size_pt` as raw `-z` units.
- **Label metadata, verbatim multiline text, and bounds warnings (`GraphLabelInfo`):** Emits `LABELMETA` and `LABELTEXT_BEGIN`/`LABELTEXT_END` using bare `type __lbt$;` (live-verified to preserve literal quotes, `$(...)`, `%` tokens, tabs, and delimiters verbatim) while skipping payload lines in `_parse_sentinel_records` to prevent sentinel spoofing. Converts `%B.left`/`top`/`width`/`height` from `1/600 inch` (`page.unit == 3`) to mm, reports `font_index`, `background`, and `frame_visible`, and flags page clipping (all objects) and layer-frame overflow (`Legend` only) without falsely marking `complete=False` on readback success.
- All new fields default to `None` / `False` / `[]` for full backward compatibility.

### 2. Static LabTalk guards (`LT016`, `LT017`)
- **`LT016`:** Hard-blocks cross-book indexed cell assignment (`[BookA]...!col(...)[...] = [BookB]...!col(...)[...]` where `BookA.lower() != BookB.lower()`), including quoted sheet names and nested `col($(cc))`, while allowing single-book copies, `==` comparisons, range-vector copies, comments, and strings.
- **`LT017`:** Hard-blocks `layer -e <non-%C>` (including quoted targets, variable/expression targets, `%C_other`, and `{layer -e ...`) using `.finditer()`, noting that `layer -e %C` **erases/removes** the active plot from the layer rather than refreshing a virtual matrix.

### 3. OriginPro 2027 traps reference
- Added [`docs/heatmaps-and-labtalk-traps.md`](heatmaps-and-labtalk-traps.md) documenting six silent OriginPro 2027 (`10.40`) traps: `doc -uw` axis-title drift, cross-book indexed cell assignment (`LT016`), `layer -e <non-%C>` (`LT017`) and erase semantics, `plotvm ... type:=image` (`220` vs `105`) and template overrides, missing `.pal` silent `ok=True`, built-in `RedWhiteBlue.PAL` stop order (`#0000FF` → `#FA160C` → `#FFFFFF`), and the 1052-byte vs 1048-byte RIFF `.PAL` binary layout.

## Upgrade note

**No new Bridge RPC was added in v0.5.1.** Wire protocol remains version `1`, and an existing Windows Origin Bridge **v0.5.0** remains wire-compatible with `origin-mcp v0.5.1`. Upgrading the Bridge alongside `v0.5.1` is optional; users do not need to close an active Origin window just to upgrade `origin-mcp` from `v0.5.0` to `v0.5.1`.

```sh
uv tool install --force git+https://github.com/crack-time/origin-mcp@v0.5.1
```

If upgrading from `v0.4.0` or earlier, also upgrade the Windows Bridge (`install-bridge --replace --auto-start --origin-user-files "<verified User Files Folder>"`) and reopen Origin so the `write_worksheet` RPC introduced in `v0.5.0` is available.

## Verification

- Offline CI gates: `ruff check .`, `ruff format --check .`, `mypy --strict src tests`, `pytest -v` (84 passed, 3 live e2e skipped), and `git diff --check`.
- Isolated OriginPro 2027 (`10.40`) scratch verification covering live probes P1–P7, M1 (`type __lbt$;` verbatim legend/quote/`$(x)`/tab/delimiter/fake-sentinel readback), and M2 (`layer.cmap.*` on plot types `105`, `220`, `226`, `242`, and `243`).
