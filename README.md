# origin-mcp

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">中文</a>
</p>

Clean-room, publication-grade **Origin / OriginPro (2026/2027) MCP server** and **Windows embedded single-toggle bridge App (`Origin MCP Bridge`)**, engineered for deterministic scientific plotting in both **Native Windows (Win-to-Win)** and **WSL-to-Windows (WSL-to-Win)** setups.

---

## Why a Clean-Room 12-Tool Architecture?

Driving OriginPro from an AI agent via raw LabTalk scripts or hundreds of thin one-to-one wrappers routinely hits silent scientific-plotting failure modes:

- **Cross-platform paths & non-ASCII filenames**: Passing WSL POSIX paths (`/home/<user>/...`) or Chinese filenames (`E:\数据\电输运.csv`) directly to `impASC` / `expGraph` silently fails or corrupts paths.
- **Silent data corruption**: `impCSV` dumps header text into data row 1; single-column `wdelrows` desynchronizes X and Y columns; plotting without binding readback can silently attach a stale dataset.
- **Multi-layer scaling & label drift**: Running `pfit2l` in the same script round-trip as `label` placement or combining `-a` and `-n` options causes labels to drift across panels with different Y spans.
- **Indistinguishable UI freezes**: Modal dialogs inside Origin block the COM/UI thread indefinitely, making a paused dialog look like a dead socket.
- **Destructive defaults**: Accidental overwrites of `.opju` files or destructive graph merges break iterative manuscript preparation.

`origin-mcp` replaces ad-hoc LabTalk guesswork with **12 strongly typed Pydantic v2 MCP tools**, a **15-rule pre-flight LabTalk static syntax guard**, **mandatory post-operation readback verification**, and a **two-thread zero-dependency Windows bridge** that separates network liveness from Origin UI-thread execution.

---

## Architecture

```text
+-------------------------------------------------------------------+
|  Windows or WSL / Linux AI Agent (Claude / Codex / Antigravity)   |
|   FastMCP stdio server (`origin-mcp`, 12 typed tools)             |
|   - protocol.py      : v1 4-byte length-prefixed JSON + auth      |
|   - paths.py         : Win-to-Win & WSL<->Win paths + staging     |
|   - labtalk.py       : unit/color converters + 15-rule guard      |
|   - bridge_client.py : TCP client + heartbeat UI-block detection  |
+---------------------------------+---------------------------------+
                                  | TCP 127.0.0.1:47631 (per-PID ephemeral fallback via
                                  | SO_EXCLUSIVEADDRUSE) + 256-bit Bearer token
                                  | Per-PID registry: %TEMP%\origin-mcp\instances\bridge-<pid>.json
                                  v
+-------------------------------------------------------------------+
|  Windows Origin 2026/2027 Embedded Python (1+ parallel instances) |
|   Single-toggle Origin App: "Origin MCP Bridge" (per-window PID)  |
|   - UX Indicator     : Origin-owned floating `MCP ON` pill        |
|                        (right-click: project, PID, port, stop)    |
|   - IO Thread        : framing, constant-time auth, instant       |
|                        `heartbeat` (never blocked by Origin UI)   |
|   - UI Thread Pump   : Win32 HWND_MESSAGE + 50 ms SetTimer        |
|                        watchdog + IsWindowEnabled modal-dialog    |
|                        guard + serialized `originpro` calls       |
|   - Log Capture      : in-memory `%Z` (`type.redirection = 2048`) |
+-------------------------------------------------------------------+
```

### Key Reliability Guarantees

- **Zero third-party dependencies in the Windows bridge**: `src/origin_mcp/bridge/` runs entirely on Origin's embedded Python stdlib + bundled `originpro` module, with zero `pip install` inside Origin.
- **True multi-project (multi-Origin-instance) safety**: Multiple Origin windows can run `Origin MCP Bridge` simultaneously via per-PID registry files (`%TEMP%\origin-mcp\instances\bridge-<pid>.json`) with `SO_EXCLUSIVEADDRUSE` port fallback, automatic race-safe stale-file pruning when an Origin window closes directly, strict per-PID toggle isolation, and an ambiguity safety guard (`AMBIGUOUS_ORIGIN_TARGET`) so an AI agent never mutates the wrong `.opju` project. All 12 tools accept an optional `target` (`project_name`, full path, `pid:<N>`, or `port:<N>`), and `origin_status(target="...", select=True)` sets a session sticky target (with zero silent fallback if that Origin closes).
- **Single-toggle Origin App UX**: One `Origin MCP Bridge` icon in Origin's Apps Gallery toggles ONLY the current Origin window ON/OFF, shows an Origin-owned draggable `MCP ON` floating status pill (right-click shows live project name, PID, port, active connection count, and `"停止当前窗口 Bridge"`), avoids popping up the Script Window (`print()`-free launch), and automatically falls back to an ephemeral loopback port if `47631` is occupied or reserved by Hyper-V/WinNAT (`WinError 10013`).
- **Instant modal-dialog detection (`ORIGIN_UI_BLOCKED`)**: The IO thread responds to `heartbeat` immediately while the UI pump monitors `IsWindowEnabled(main_hwnd)` and `GetWindow(main_hwnd, GW_ENABLEDPOPUP)`. If a UI RPC times out, the client probes `heartbeat` and reports `ORIGIN_UI_BLOCKED` (with modal dialog title and recovery guidance) instead of an opaque timeout.
- **Zero-drift multi-layer labels**: `origin_place_labels` isolates `pfit2l margin:=tight` in its own dedicated bridge round-trip, creates labels in a subsequent round-trip using 2-step `label -s -n <name> <text>;` (avoiding `-a`/`-n` collisions), converts uniform physical `dy_mm` offsets across panels with different Y spans, and reads back every label's `.x`/`.y` to raise `LABEL_DRIFT_DETECTED` on drift.
- **Mandatory data-binding readback**: `origin_compose_figure` locks `layer.unit = 4` (mm) and `layer.fixed = 1`, plots by exact `<BookShortName>_<Col>`, and reads back `xof(%C)` and `%C` (first/mid/last samples) to raise `DATA_BINDING_MISMATCH` if a stale dataset was bound.
- **Atomic cross-platform staging (Win-to-Win & WSL-to-Win)**: `origin_import_table`, `origin_render_preview`, and `origin_export_figure` automatically detect native Windows (`win-to-win`) vs WSL (`wsl-to-win`), stage non-ASCII/long paths through `%TEMP%\origin-mcp-staging` with safe ASCII filenames, write default previews to `%TEMP%\origin-mcp-previews` on Windows (or `/tmp/origin-mcp-previews` on WSL), and clean up with transient Windows file-lock retry in `finally`.
- **Non-destructive by default**: Never auto-saves or overwrites `.opju`; `origin_merge_graphs` defaults to `keep_sources=True`; `origin_export_figure` defaults to PNG-only (`fmt="png"`, with `fmt="pdf"` emitted only when explicitly requested).

---

## The 12 MCP Tools

| # | Tool | Purpose |
| --- | --- | --- |
| 1 | `origin_status` | Discover all live Origin instances (`instances`), select a session default (`select=True`), clear selection, inspect UI health, or stop target bridge(s) (`stop_bridge=True`, explicit `target` or `target="all"` when 2+ live) |
| 2 | `origin_list_project` | Structured JSON listing of all graphs & workbooks via `doc -e P`/`W` + `pe_path` with physical mm dimensions |
| 3 | `origin_inspect_graph` | Deep readback of layers (mm geometry, `fixed`, axes/ticks), plotted datasets (first/mid/last samples), and labels |
| 4 | `origin_import_table` | Auto-stage CSV/TXT/DAT to Windows Temp -> `pe_cd` -> `newbook` -> `impASC` (`options.Sparklines:=0`) -> readback verify -> cleanup |
| 5 | `origin_edit_worksheet` | Derive formula columns preserving original columns, set Long Name/Units/Comments/designation, full-row deletion across all columns |
| 6 | `origin_compose_figure` | Declarative multi-layer physical-size (mm, `layer.fixed=1`) figure builder with mandatory dataset readback assertions |
| 7 | `origin_style_layers` | Declarative `pt` line widths, `#RRGGBB` colors, closed 4-sided box, outward ticks, explicit float tick lengths, optional corner-minor-tick check |
| 8 | `origin_place_labels` | Atomic 3-stage drift-proof label placement (isolated `pfit2l` round-trip, `dy_mm` physical conversion, mandatory readback drift check) |
| 9 | `origin_merge_graphs` | Non-destructive `merge_graph` (`keep_sources=True` default, `+char(10)$+` delimiter, grid layout) |
| 10 | `origin_render_preview` | Activate graph, export PNG preview to a local path (`%TEMP%\origin-mcp-previews` on Windows), return physical mm/cm + PNG pixel dimensions for visual QA |
| 11 | `origin_export_figure` | Export publication PNG (default PNG-only; explicit PDF supported) at specified DPI with verified output dimensions |
| 12 | `origin_run_labtalk` | Escape hatch with in-memory `%Z` (`type.redirection = 2048`) log capture, 15-rule pre-flight static syntax guard (`allow_unsafe=False` default), and UI-block detection |

*(All 12 tools accept an optional `target` parameter — project filename/stem, full Windows or WSL path, `pid:<N>`, or `port:<N>` — which can be omitted when only one Origin instance is connected or after pinning a session default via `origin_status(target="...", select=True)`.)*

---

## Installation

`origin-mcp` supports **Native Windows (Win-to-Win)** and **WSL-to-Windows (WSL-to-Win)** as first-class runtime modes, auto-detected at startup (`win-to-win` vs `wsl-to-win`).

### 1. Install `origin-mcp`

**Native Windows (PowerShell / cmd.exe, Python 3.11+):**

```powershell
uv tool install git+https://github.com/crack-time/origin-mcp
```

**WSL / Linux (Bash / zsh, Python 3.11+):**

```bash
uv tool install git+https://github.com/crack-time/origin-mcp
```

**Development / editable install (either platform):**

```bash
git clone https://github.com/crack-time/origin-mcp.git /path/to/origin-mcp
cd /path/to/origin-mcp
uv sync --dev
```

### 2. Install the Windows Origin Embedded Bridge App

Run from **Windows PowerShell** (auto-detects `%LOCALAPPDATA%\OriginLab\Apps`) or **WSL** (auto-detects `/mnt/c/Users/<user>/AppData/Local/OriginLab/Apps`). This generates the `Origin MCP Bridge` single-toggle App + 64x64 RGBA icon, registers it in `OPXList.xml`, and cleans up any legacy two-app install when `--replace` is passed:

```bash
origin-mcp install-bridge --replace
```

*(If running from a dev checkout without `uv tool install`, prefix commands with `uv run`.)*

### 3. Toggle the Bridge Inside Origin 2026/2027

1. Restart Origin (or refresh the Apps Gallery) so **Origin MCP Bridge** appears.
2. Click **Origin MCP Bridge** in the Apps Gallery to toggle **ON** for that Origin window (repeat in as many Origin windows as needed):
   - A native confirmation dialog reports the current project name, PID, and active loopback port.
   - An Origin-owned draggable **`MCP ON`** floating status pill appears near that Origin window's top-right caption area (right-click to inspect live project/PID/port or click **停止当前窗口 Bridge**).
3. Click **Origin MCP Bridge** again, right-click the **`MCP ON`** pill -> **停止当前窗口 Bridge**, close the Origin window, or run `origin-mcp status --stop [--target <selector|all>]` to stop cleanly.

### 4. Configure Your MCP Client

Add `origin-mcp` as a stdio MCP server in your client configuration (for example, Claude Code, Codex, Antigravity, or any MCP-compatible client):

**Native Windows (`win-to-win`):**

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

If your Windows MCP client launches without `%USERPROFILE%\.local\bin` on `PATH`, specify the full executable path:

```json
{
  "mcpServers": {
    "origin": {
      "command": "C:\\Users\\<user>\\.local\\bin\\origin-mcp.exe",
      "args": ["serve"]
    }
  }
}
```

**WSL-to-Windows (`wsl-to-win`):**

```json
{
  "mcpServers": {
    "origin": {
      "command": "/home/<user>/.local/bin/origin-mcp",
      "args": ["serve"]
    }
  }
}
```

Or invoke a local dev checkout via `uv` on either platform:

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
# Check runtime_mode (win-to-win / wsl-to-win), path detection, Apps dir, per-PID registry, and all live bridges
origin-mcp doctor

# List all live Origin instances (or inspect a specific one with --target)
origin-mcp status
origin-mcp status --target "电输运.opju"

# Gracefully stop a specific Origin bridge (or all connected Origin bridges)
origin-mcp status --stop --target "pid:12345"
origin-mcp status --stop --target all
```

### Environment Variables (Optional Overrides)

| Variable | Purpose |
| --- | --- |
| `ORIGIN_MCP_BRIDGE_HANDSHAKE` | Pin both bridge and client to a single explicit handshake JSON path (disables multi-instance registry scanning) |
| `ORIGIN_MCP_BRIDGE_PORT` | Preferred Windows loopback port (default: `47631`) |
| `ORIGIN_MCP_TEMP_DIR` | Windows Temp directory used for staging and default handshake (on Windows accounts with non-ASCII usernames such as `C:\Users\张三`, set e.g. `C:\OriginMCPTemp` if 8.3 short paths are disabled; verified by `origin-mcp doctor` via `windows_temp_ascii_safe`) |
| `ORIGIN_MCP_PREVIEW_DIR` | Directory used for default `origin_render_preview` PNG cache |
| `ORIGIN_MCP_APPS_DIR` | Target OriginLab `Apps` directory for `install-bridge` |
| `ORIGIN_MCP_WIN_USER` | Windows username override (primarily for WSL auto-detection from `/mnt/c/Users`) |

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
