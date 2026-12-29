# origin-mcp

Clean-room, publication-grade **Origin / OriginPro (2026/2027) MCP server** and **Windows Origin embedded Python bridge**, engineered for deterministic WSL-to-Windows scientific plotting.

Instead of exposing hundreds of thin wrappers or relying on fragile raw LabTalk checklists, `origin-mcp` codifies verified Origin 2027 workflows into **12 strongly typed Pydantic v2 MCP tools**, a **pre-flight LabTalk static syntax guard**, and a **two-thread Windows bridge** that distinguishes modal-dialog UI freezes from dead connections immediately.

---

## Architecture

```
+-------------------------------------------------------------+
|  WSL / Linux AI Agent (Claude / Codex / Antigravity / etc.) |
|   FastMCP stdio server (`origin-mcp`, 12 typed tools)       |
|   - protocol.py      : v1 4-byte length-prefixed JSON + auth|
|   - wsl_path.py      : WSL<->Win path + atomic Temp staging |
|   - labtalk.py       : converters + 14-rule static guard    |
|   - bridge_client.py : TCP client + heartbeat UI-block check|
+-----------------------------+-------------------------------+
                              | TCP 127.0.0.1:47631
                              | 256-bit Bearer token (bridge.json)
                              v
+-------------------------------------------------------------+
|  Windows Origin 2027 Embedded Python (stdlib + originpro)   |
|   - IO Thread        : framing, constant-time auth, instant |
|                        `heartbeat` (never waits on UI)      |
|   - UI Thread Pump   : Win32 HWND_MESSAGE + 50 ms SetTimer  |
|                        watchdog + IsWindowEnabled modal     |
|                        dialog guard + serialized originpro  |
|   - Log Capture      : hidden Notes `type.redirection = 2`  |
+-------------------------------------------------------------+
```

### Key Reliability Guarantees
- **Zero third-party dependencies in the Windows bridge**: `src/origin_mcp/bridge/` uses only Python stdlib + Origin's bundled `originpro` module.
- **Instant modal-dialog detection (`ORIGIN_UI_BLOCKED`)**: The IO thread responds to `heartbeat` immediately while the UI pump checks `IsWindowEnabled(main_hwnd)` and `GetWindow(main_hwnd, GW_ENABLEDPOPUP)`. When a UI RPC times out, the client probes `heartbeat` to report `ORIGIN_UI_BLOCKED` (with modal dialog title and recovery instructions) instead of a generic timeout.
- **Zero-drift multi-layer labels**: `origin_place_labels` isolates `pfit2l margin:=tight` into its own dedicated bridge round-trip, places labels in a subsequent round-trip with 2-step `label -s -n <name> <text>;` creation (never `-a`/`-n` collision), supports uniform physical `dy_mm` offsets across differing Y-spans, and reads back every label's `.x`/`.y` to raise `LABEL_DRIFT_DETECTED` on drift.
- **Mandatory data-binding readback**: `origin_compose_figure` locks `layer.unit = 4` (mm) and `layer.fixed = 1`, plots by exact `<BookShortName>_<Col>`, and reads back `xof(%C)` and `%C` (first/mid/last) to raise `DATA_BINDING_MISMATCH` if a stale dataset was bound.
- **WSL <-> Windows atomic staging**: `origin_import_table`, `origin_render_preview`, and `origin_export_figure` stage through Windows Temp with guaranteed cleanup in `finally`.
- **Non-destructive by default**: Never auto-saves or overwrites `.opju`; `origin_merge_graphs` defaults to `keep_sources=True`; `origin_export_figure` defaults to PNG-only (PDF only when explicitly requested).

---

## The 12 MCP Tools

| # | Tool | Purpose |
| --- | --- | --- |
| 1 | `origin_status` | Bridge connectivity, Origin version, active `.opju`/window, UI-thread health, or `stop_bridge=True` graceful release |
| 2 | `origin_list_project` | Structured JSON listing of all graphs & workbooks via `doc -e P`/`W` + `pe_path` with mm dimensions |
| 3 | `origin_inspect_graph` | Deep readback of layers (mm geometry, `fixed`, axes/ticks), plotted datasets (first/mid/last samples), and labels |
| 4 | `origin_import_table` | Auto-stage CSV/TXT/DAT to Windows Temp -> `pe_cd` -> `newbook` -> `impASC` (`options.Sparklines:=0`) -> readback verify -> cleanup |
| 5 | `origin_edit_worksheet` | Derive formula columns preserving originals, set Long Name/Units/Comments/designation, full-row deletion across all columns |
| 6 | `origin_compose_figure` | Declarative multi-layer physical-size (mm, `layer.fixed=1`) figure builder with mandatory dataset readback assertions |
| 7 | `origin_style_layers` | Declarative `pt` widths, `#RRGGBB` colors, closed 4-sided box, outward ticks, explicit float tick lengths, optional corner-minor-tick check |
| 8 | `origin_place_labels` | Atomic 3-stage drift-proof label placement (isolated `pfit2l` round-trip, `dy_mm` conversion, mandatory readback drift check) |
| 9 | `origin_merge_graphs` | Non-destructive `merge_graph` (`keep_sources=True` default, `+char(10)$+` delimiter, grid layout) |
| 10 | `origin_render_preview` | Activate graph, export PNG preview to WSL path, return physical mm/cm + PNG pixel dimensions for visual QA |
| 11 | `origin_export_figure` | Export publication PNG (default PNG-only; explicit PDF supported) at specified DPI with verified output dimensions |
| 12 | `origin_run_labtalk` | Escape hatch with hidden-Notes `type` log capture, 14-rule pre-flight static syntax guard (`allow_unsafe=False` default), and UI-block detection |

---

## Installation & CLI

```bash
# 1. Install dependencies & package in editable/dev mode via uv
uv sync --dev

# 2. Install the single-toggle Windows Origin 2027 App ("Origin MCP Bridge")
uv run origin-mcp install-bridge --replace

# 3. Inside Origin 2027, click "Origin MCP Bridge" in the Apps Gallery to toggle ON
#    - Window title displays `[MCP Bridge: ON]` and a Windows system tray icon appears
#    - Click "Origin MCP Bridge" again (or run `origin-mcp status --stop`) to toggle OFF cleanly

# 4. Run diagnostics from WSL
uv run origin-mcp doctor
uv run origin-mcp status

# 5. Stop remotely from WSL if needed before closing Origin 2027
uv run origin-mcp status --stop
```

To run as a stdio MCP server (for MCP client configuration):

```bash
origin-mcp
# or explicitly:
origin-mcp serve
```

---

## Development & Verification

```bash
# Offline unit & loopback mock-bridge tests (live Origin E2E tests skipped by default)
uv run pytest

# Strict type checking
uv run mypy --strict src tests

# Linting & formatting
uv run ruff check src tests
uv run ruff format --check src tests

# Live Origin 2027 end-to-end suite (requires Origin 2027 with bridge started)
uv run pytest tests/e2e_origin_live.py --run-live-origin
```
