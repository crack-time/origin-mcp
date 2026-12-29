# origin-mcp

Clean-room, publication-grade **Origin / OriginPro (2026/2027) MCP server** and **Windows embedded single-toggle bridge App (`Origin MCP Bridge`)**, engineered for deterministic WSL-to-Windows scientific plotting.

---

## Why a Clean-Room 12-Tool Architecture?

Driving OriginPro from an AI agent via raw LabTalk scripts or hundreds of thin one-to-one wrappers routinely hits silent scientific-plotting failure modes:

- **WSL POSIX paths & non-ASCII filenames**: Passing `/home/<user>/...` or Chinese filenames directly to `impASC` / `expGraph` silently fails or corrupts paths.
- **Silent data corruption**: `impCSV` dumps header text into data row 1; single-column `wdelrows` desynchronizes X and Y columns; plotting without binding readback can silently attach a stale dataset.
- **Multi-layer scaling & label drift**: Running `pfit2l` in the same script round-trip as `label` placement or combining `-a` and `-n` options causes labels to drift across panels with different Y spans.
- **Indistinguishable UI freezes**: Modal dialogs inside Origin block the COM/UI thread indefinitely, making a paused dialog look like a dead socket.
- **Destructive defaults**: Accidental overwrites of `.opju` files or destructive graph merges break iterative manuscript preparation.

`origin-mcp` replaces ad-hoc LabTalk guesswork with **12 strongly typed Pydantic v2 MCP tools**, a **14-rule pre-flight LabTalk static syntax guard**, **mandatory post-operation readback verification**, and a **two-thread zero-dependency Windows bridge** that separates network liveness from Origin UI-thread execution.

---

## Architecture

```text
+-------------------------------------------------------------------+
|  WSL / Linux AI Agent (Claude / Codex / Antigravity / MCP client) |
|   FastMCP stdio server (`origin-mcp`, 12 typed tools)             |
|   - protocol.py      : v1 4-byte length-prefixed JSON + auth      |
|   - wsl_path.py      : WSL<->Win path + atomic Temp staging       |
|   - labtalk.py       : unit/color converters + 14-rule guard      |
|   - bridge_client.py : TCP client + heartbeat UI-block detection  |
+---------------------------------+---------------------------------+
                                  | TCP 127.0.0.1:47631 (ephemeral fallback on WinError 10013)
                                  | 256-bit Bearer token (`bridge.json` handshake)
                                  v
+-------------------------------------------------------------------+
|  Windows Origin 2026/2027 Embedded Python (stdlib + originpro)    |
|   Single-toggle Origin App: "Origin MCP Bridge"                   |
|   - UX Indicator     : `[MCP Bridge: ON]` title + system tray icon|
|   - IO Thread        : framing, constant-time auth, instant       |
|                        `heartbeat` (never blocked by Origin UI)   |
|   - UI Thread Pump   : Win32 HWND_MESSAGE + 50 ms SetTimer        |
|                        watchdog + IsWindowEnabled modal-dialog    |
|                        guard + serialized `originpro` calls       |
|   - Log Capture      : hidden Notes `type.redirection = 2`        |
+-------------------------------------------------------------------+
```

### Key Reliability Guarantees

- **Zero third-party dependencies in the Windows bridge**: `src/origin_mcp/bridge/` runs entirely on Origin's embedded Python stdlib + bundled `originpro` module, with zero `pip install` inside Origin.
- **Single-toggle Origin App UX**: One `Origin MCP Bridge` icon in Origin's Apps Gallery toggles the bridge ON/OFF, displays `[MCP Bridge: ON]` in Origin's main window title, shows a Windows system tray icon, avoids popping up the Script Window (`print()`-free launch), and automatically falls back to an ephemeral loopback port if `47631` is reserved by Hyper-V/WinNAT (`WinError 10013`).
- **Instant modal-dialog detection (`ORIGIN_UI_BLOCKED`)**: The IO thread responds to `heartbeat` immediately while the UI pump monitors `IsWindowEnabled(main_hwnd)` and `GetWindow(main_hwnd, GW_ENABLEDPOPUP)`. If a UI RPC times out, the client probes `heartbeat` and reports `ORIGIN_UI_BLOCKED` (with modal dialog title and recovery guidance) instead of an opaque timeout.
- **Zero-drift multi-layer labels**: `origin_place_labels` isolates `pfit2l margin:=tight` in its own dedicated bridge round-trip, creates labels in a subsequent round-trip using 2-step `label -s -n <name> <text>;` (avoiding `-a`/`-n` collisions), converts uniform physical `dy_mm` offsets across panels with different Y spans, and reads back every label's `.x`/`.y` to raise `LABEL_DRIFT_DETECTED` on drift.
- **Mandatory data-binding readback**: `origin_compose_figure` locks `layer.unit = 4` (mm) and `layer.fixed = 1`, plots by exact `<BookShortName>_<Col>`, and reads back `xof(%C)` and `%C` (first/mid/last samples) to raise `DATA_BINDING_MISMATCH` if a stale dataset was bound.
- **Atomic WSL <-> Windows staging**: `origin_import_table`, `origin_render_preview`, and `origin_export_figure` stage files through Windows Temp with safe ASCII staging names and guaranteed cleanup in `finally`.
- **Non-destructive by default**: Never auto-saves or overwrites `.opju`; `origin_merge_graphs` defaults to `keep_sources=True`; `origin_export_figure` defaults to PNG-only (`formats=["png"]`, with PDF emitted only when explicitly requested).

---

## The 12 MCP Tools

| # | Tool | Purpose |
| --- | --- | --- |
| 1 | `origin_status` | Bridge connectivity, Origin version, active `.opju`/window, UI-thread health, or graceful `stop_bridge=True` shutdown |
| 2 | `origin_list_project` | Structured JSON listing of all graphs & workbooks via `doc -e P`/`W` + `pe_path` with physical mm dimensions |
| 3 | `origin_inspect_graph` | Deep readback of layers (mm geometry, `fixed`, axes/ticks), plotted datasets (first/mid/last samples), and labels |
| 4 | `origin_import_table` | Auto-stage CSV/TXT/DAT to Windows Temp -> `pe_cd` -> `newbook` -> `impASC` (`options.Sparklines:=0`) -> readback verify -> cleanup |
| 5 | `origin_edit_worksheet` | Derive formula columns preserving original columns, set Long Name/Units/Comments/designation, full-row deletion across all columns |
| 6 | `origin_compose_figure` | Declarative multi-layer physical-size (mm, `layer.fixed=1`) figure builder with mandatory dataset readback assertions |
| 7 | `origin_style_layers` | Declarative `pt` line widths, `#RRGGBB` colors, closed 4-sided box, outward ticks, explicit float tick lengths, optional corner-minor-tick check |
| 8 | `origin_place_labels` | Atomic 3-stage drift-proof label placement (isolated `pfit2l` round-trip, `dy_mm` physical conversion, mandatory readback drift check) |
| 9 | `origin_merge_graphs` | Non-destructive `merge_graph` (`keep_sources=True` default, `+char(10)$+` delimiter, grid layout) |
| 10 | `origin_render_preview` | Activate graph, export PNG preview to WSL path, return physical mm/cm + PNG pixel dimensions for visual QA |
| 11 | `origin_export_figure` | Export publication PNG (default PNG-only; explicit PDF supported) at specified DPI with verified output dimensions |
| 12 | `origin_run_labtalk` | Escape hatch with hidden-Notes `type` log capture, 14-rule pre-flight static syntax guard (`allow_unsafe=False` default), and UI-block detection |

---

## Installation

### 1. Install `origin-mcp` in WSL / Linux

**Option A — Global CLI install via `uv tool` (recommended for MCP clients):**

```bash
uv tool install git+https://github.com/crack-time/origin-mcp.git
```

Or install from a local clone:

```bash
git clone https://github.com/crack-time/origin-mcp.git /path/to/origin-mcp
uv tool install /path/to/origin-mcp
```

**Option B — Development / editable install:**

```bash
git clone https://github.com/crack-time/origin-mcp.git /path/to/origin-mcp
cd /path/to/origin-mcp
uv sync --dev
```

### 2. Install the Windows Origin Embedded Bridge App

Run from WSL (auto-detects `C:\Users\<user>\AppData\Local\OriginLab\Apps`, generates the `Origin MCP Bridge` single-toggle App + 64x64 RGBA icon + tray `.ico`, registers it in `OPXList.xml`, and cleans up any legacy two-app install when `--replace` is passed):

```bash
origin-mcp install-bridge --replace
```

*(If running from a dev checkout without `uv tool install`, prefix commands with `uv run`.)*

### 3. Toggle the Bridge Inside Origin 2026/2027

1. Restart Origin (or refresh the Apps Gallery) so **Origin MCP Bridge** appears.
2. Click **Origin MCP Bridge** in the Apps Gallery to toggle **ON**:
   - Origin's main window title appends `[MCP Bridge: ON]`.
   - A Windows system tray icon appears showing the active loopback port.
3. Click **Origin MCP Bridge** again (or run `origin-mcp status --stop` from WSL) to toggle **OFF** cleanly before closing Origin.

### 4. Configure Your MCP Client

Add `origin-mcp` as a stdio MCP server in your client configuration (for example, Claude Code, Codex, Antigravity, or any MCP-compatible client):

```json
{
  "mcpServers": {
    "origin": {
      "command": "origin-mcp",
      "args": ["serve"]
    }
  }
}
```

If your MCP client launches without `~/.local/bin` on `PATH`, use the full binary path (for example `/home/<user>/.local/bin/origin-mcp`) or invoke via `uv`:

```json
{
  "mcpServers": {
    "origin": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/origin-mcp", "origin-mcp", "serve"]
    }
  }
}
```

---

## Diagnostics & Live Verification

```bash
# Check WSL/Windows path detection, Apps dir, handshake file, and live bridge health
origin-mcp doctor

# Query live Origin version, active window, and UI-thread status
origin-mcp status

# Gracefully stop the Origin bridge remotely from WSL
origin-mcp status --stop
```

### Environment Variables (Optional Overrides)

| Variable | Purpose |
| --- | --- |
| `ORIGIN_MCP_BRIDGE_HANDSHAKE` | Explicit path to `bridge.json` handshake file |
| `ORIGIN_MCP_BRIDGE_PORT` | Preferred Windows loopback port (default: `47631`) |
| `ORIGIN_MCP_TEMP_DIR` | Windows Temp directory used for staging and default handshake |
| `ORIGIN_MCP_APPS_DIR` | Target OriginLab `Apps` directory for `install-bridge` |
| `ORIGIN_MCP_WIN_USER` | Windows username override when auto-detection from `/mnt/c/Users` is ambiguous |

---

## Development & Testing

```bash
# Offline unit & loopback mock-bridge tests (live Origin E2E tests skipped by default)
uv run pytest -v

# Strict type checking
uv run mypy --strict src tests

# Linting & formatting
uv run ruff check src tests
uv run ruff format --check src tests

# Live Origin 2026/2027 end-to-end suite (requires Origin running with bridge toggled ON)
uv run pytest tests/e2e_origin_live.py --run-live-origin
```

---

## License

MIT — see [LICENSE](LICENSE).
