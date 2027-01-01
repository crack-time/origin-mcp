# origin-mcp v0.6.0

This release adds typed plotting, structured heatmap controls, and
font-preserving canvas resize to the existing 12 tools.

## Plot and style graphs

- `origin_compose_figure` accepts native line, scatter, line+symbol, column,
  horizontal bar, area, histogram, box, and pre-binned polar bar plots. It
  verifies the indexed dataset binding and native plot type. Polar bar plots
  support explicit angular and radial scales, an optional reference circle,
  and independent tick styles. Partial polar styling preserves layer sizing
  and unspecified tick directions. [Typed plotting PR](https://github.com/crack-time/origin-mcp/pull/11)
- Compose a dedicated virtual-matrix heatmap layer from a worksheet. Binding
  readback verifies the native type, backing sheet, dimensions, and samples.
  The same figure can also contain separate Cartesian layers.
- Style a type-105 heatmap using its layer and plot indices. Named palettes
  are checked in the target Origin palette directories. Three RGB stops
  produce a reusable 1052-byte RIFF PAL in the target User Files Folder.
  Origin reports the applied palette, Z bounds and level counts. The palette
  edit verifies the open project and the native graph, layer, and plot IDs
  captured during preflight before it changes any graph settings.
- Resize a 2D canvas in millimeters and verify its dimensions, layer frames,
  and fonts. The tool restores original layer sizing modes and page settings,
  and reports title and legend drift or clipping. An interrupted resize can
  leave one dimension written. Recovery restores and verifies the temporary
  settings on surviving original layers of the same graph, including after a
  graph rename or layer reorder. Unverified settings stay pending. When the
  only remaining entries are verified missing layers, the user can authorize
  abandoning their recovery. Copy the reported confirmation into
  `page_size.abandon_missing_recovery` on a retry of the same graph in the
  same open project. The retry validates the exact record and reports
  abandoned layer IDs alongside the final dimensions. Frame, font, and label
  readback uses the restored layer modes.

See [structured plotting](typed-plotting.md) for payloads and readback.

## Upgrade and client migration

The package and bundled Bridge are stamped v0.6.0. The wire protocol stays at
version 1 and the Bridge exposes the same RPCs. Existing Bridge versions
0.5.0 and 0.5.1 can stay installed. `origin-mcp doctor` reports their upgrade
as optional. When upgrading from v0.4.0 or earlier, update the Bridge for
automatic per-PID discovery and the native `write_worksheet` RPC.

For `origin_inspect_graph`, migrate consumers of `style.symbol_size_pt` to
`style.symbol_size_raw`. The new field returns the integer read from LabTalk
`get -z`. Its physical units are unverified. The compose and style request
fields named `symbol_size_pt` keep their names and behavior.

Graph inspection now protects multiline labels containing literal frame
markers. LT017 also detects a bad `layer -e` target on the next line.
`layer -e %C` deletes the active plot. Edit the backing worksheet to update
a virtual matrix. [Origin heatmap and LabTalk notes](heatmaps-and-labtalk-traps.md)

## Verification scope

The live checks used OriginPro 2027 (10.40) with Bridge 0.5.0 from WSL and native
Windows. The Bridge protocol and compatibility paths also passed offline
checks. Origin 2026 and a live Bridge 0.5.1 were unavailable for this release
check. Optional matrix sample readback can still fail for inherited type-242
virtual wireframes, while inspection retains the verified plot type and
source reference.
