# Heatmaps & OriginPro 2027 LabTalk Traps

Field-verified reference for `origin-mcp` on OriginPro 2027 (`10.40`). All entries below come from isolated live scratch probes against a blank project.

## Six Silent Origin / LabTalk Traps

| # | Trap | Symptom | Guard / Recommended Fix |
| --- | --- | --- | --- |
| 1 | `doc -uw` axis-title drift | Modifying `XB.text$`/`YL.text$` or axis ranges and then running `doc -uw` can drift `XB.y` / `YL.x` without raising an error. | **Docs + warning:** Re-read `XB`/`YL` coordinates via `origin_inspect_graph` after any `doc -uw` call. Note: `doc -uw` is **not** required to preserve font sizes during `page.kar=0; layer.fixed=1;` page resizes. |
| 2 | Cross-book indexed cell assignment | `[BookA]1!col($(cc))[$(rr)] = [BookB]1!col($(cc))[$(rr)];` silently no-ops. | **Static guard `LT016` (hard block):** Assign via range column vectors (`range rsrc = [BookB]1!$(cc); range rdst = [BookA]1!$(cc); rdst = rsrc;`) or use `origin_edit_worksheet`. Single-book self-copies are allowed. |
| 3 | `layer -e <non-%C>` | `layer -e VM3;` or `layer -e 2;` silently no-ops while returning `ok=True`. | **Static guard `LT017` (hard block):** `layer -e` only accepts `%C` (`layer.plot = <index>; layer -e %C;`). **Important:** `layer -e %C` **erases/removes** the active plot from the layer — it does *not* refresh a virtual-matrix plot. To update heatmap cell values, edit the backing workbook in place (Origin updates VM cells automatically). |
| 4 | `plotvm ... type:=image` (`220` vs `105`) | `plotvm ... type:=image ogl:=<new>` creates plot type `220` (image plot) rather than `105` (heatmap); existing-layer targeting is reported in field feedback to behave similarly. Templates can also override `type:=` (`template:=cmap` produces `204`; omitting `type:=` with `template:=heatmap` defaults to `226` contour). | **Docs + explicit `type:=105`:** Always pass explicit `type:=105` when creating a heatmap with `plotvm`, and verify `native_plot_type == 105` via `origin_inspect_graph`. |
| 5 | Missing `.pal` returns `ok=True` | Both `layer.cmap.palette$ = "missing.pal"` and `layer.cmap.load("<missing>")` return `ok=True` and echo the bogus string silently. | **Docs (runtime preflight planned in Phase B):** Verify `.pal` existence under `<OriginProgram>\Palettes\` (`system.path.program$ + "Palettes\\"`) or `<UserFiles>\Palettes\` (`%YPalettes\\`) before applying. |
| 6 | Built-in `RedWhiteBlue.PAL` order & 1048 vs 1052-byte RIFF `.PAL` | Origin 2027's built-in `RedWhiteBlue.PAL` runs **blue → red → white** (`#0000FF` → `#FA160C` → `#FFFFFF`), *not* blue → white → red. Standard 1048-byte Microsoft RIFF `.PAL` files lack the 4-byte Origin trailer. | **Docs (diverging generator planned in Phase B):** Mirror the 1052-byte layout verified below when generating 3-stop diverging palettes (`Blue → White → Red`). |

## Verified LabTalk Readback Facts (OriginPro 2027 `10.40`)

### Virtual Matrix (`VM`) Resolution
- `vmatrix` dotted metadata properties (`.range$`, `.book$`, `.sheet$`, `.source$`, `.src$`, etc.) fail silently; only `.nrows`, `.ncols`, `.name$`, and linear indexing `__vm[i]` work.
- Pure LabTalk `range -wx __rx = <pi>; range -wy __ry = <pi>; range -wz __rz = <pi>;` resolves backing `[Book]Sheet!Col` references across `plotvm` types `105`, `220`, and `226`.
- Editing the backing workbook cell updates `__vm[i]` immediately without re-binding, though `layer.cmap.zmin`/`zmax` do not auto-rescale.

### `layer.cmap` Read/Write
- Verified live on OriginPro 2027 (`10.40`) for plot types `105` (heatmap), `220` (image), `226` (VM contour), `242` (3D colormap surface), and `243` (XYZ contour): `palette$`, `zmin`, `zmax`, `numMajorLevels`, `numMinorLevels` (plus `load()`, `SetLevels(1)`, `updateScale()` tested on `105`).
- Inline `origin_inspect_graph` `CMAP` readback is restricted strictly to those 5 verified IDs (`COLORMAP_PLOT_TYPES`). Other 3D/contour candidates (`103`, `183`, `184`, `185`, `240`, `245`) are untested on this build and intentionally excluded from inline readback so an unsupported property cannot abort inspection.
- **XY layer trap:** Reading `layer.cmap.*` on a non-colormap XY layer (`202`) aborts the script silently; always gate reads on verified colormap plot types.
- Invalid properties that abort silently: `layer.cmap.numLevels`, `.scale`, `.link`, `.stretch`.
- `system.path.user$` is invalid; use `%Y` or `system.path.ini$` for the User Files Folder.

### Curve Color & Style Encoding (`get __dp` / `get %C`)
- `-c` / `-cl`: Indexed legacy colors return small integers (`< 0x01000000`). Custom `color(R,G,B)` and default RGB curves return `0x01000000 | (B << 16) | (G << 8) | R` (`0x01BBGGRR`, red in LSB):
  - `color(255,0,0)` → `0x010000FF`
  - `color(0,255,0)` → `0x0100FF00`
  - `color(0,0,255)` → `0x01FF0000`
  - `color(33,102,172)` → `0x01AC6621` (`#2166AC`)
- `-w`: line width in `1/500 pt` (`750` = `1.5 pt`).
- `-d`: line style integer.
- `-k`: symbol shape integer.
- `-z`: symbol size integer.

### Graphic Objects (`XB`, `YL`, `Legend`, `ColorScale`) & Units
- Inside `doc -e G`: `XB`, `YL`, `XT`, `YR`, and `Legend` report `%B.type == 0`; `ColorScale` objects (`3DCOLOR`, `SPECTRUM1`) report `%B.type == 3`.
- `%B.left`, `%B.top`, `%B.width`, and `%B.height` are **always in `1/600 inch` (`page.unit == 3`)**, regardless of `page.unit` or `layer.unit`. Convert to mm with `value * 25.4 / 600.0`.
- `%B.font` returns an integer font index (`%B.fontname$` is invalid).
- `%B.background` is `0` for transparent/frameless labels and `1` for boxed labels (such as `Legend`).
- `%B.text$` preserves multiline text with `\r\n`.

### Built-in Origin 2027 RIFF `.PAL` Binary Layout
- Little-endian header (24 bytes): `b"RIFF"` + `uint32(riff_size)` + `b"PAL "` + `b"data"` + `uint32(data_size)` + `uint16(0x0300)` + `uint16(256)`.
- Followed by 256 `PALETTEENTRY` structs (`R, G, B, 0x00`, 1024 bytes).
- **1052-byte variant** (e.g. `RedWhiteBlue.PAL`, `Blue.PAL`, `Rainbow.pal`): `riff_size = 1044`, `data_size = 1032`, plus 4 trailing bytes (`00 00 00 00` for `RedWhiteBlue.PAL`/`Blue.PAL`; `53 56 56 53` for `Rainbow.pal`).
- **1048-byte variant** (e.g. `BuRdYl.pal`, `Fire.pal`): `riff_size = 1040`, `data_size = 1028`, no trailing bytes.
- Verified `RedWhiteBlue.PAL` stops: `[0]=#0000FF`, `[127]=#FA170C`, `[128]=#FA160C`, `[255]=#FFFFFF`.
