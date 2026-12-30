# origin-mcp v0.5.0

## Highlights

### 1. Discovery reliability and diagnostics
- Widened default discovery/heartbeat timeouts to `3.0s` (connect timeout `min(1.25, hb_timeout)`) to provide headroom over Origin 2027 IO-thread response latency.
- Added one bounded retry (`50 ms` backoff) on transient `TimeoutError` during discovery heartbeat probing. `AUTH_FAILED`, `ECONNREFUSED`, and other non-timeout errors are never retried.
- Added structured `DiscoveryFailure` entries (`unreachable_details`) on `DiscoveryReport` covering `timeout`, `connection_refused`, `connection_error`, `auth_failed`, `pid_mismatch`, `protocol_mismatch`, and `malformed_response`.
- Unified empty-discovery error payloads across `for_target()`, `origin_status`, and `origin-mcp doctor`:
  - Reports accurate failure messages when valid handshake files exist on disk but timed out or failed probing instead of saying only `"No live Origin bridge instances found."`.
  - Omits unused `legacy_handshake_path` (`bridge.json`) from pure registry-mode error details.
  - Aligns `doctor`'s `error.details` schema with `origin_status` / `for_target` (`instances_dir`, `pruned_stale_files`, `unreachable_files`, `unreachable_details`).
- Skipped redundant UI-thread `status` RPCs inside `for_target()` for single-instance resolution, active sticky selection, and explicit `pid:<N>` / `port:<N>` targeting. Multi-instance name/path disambiguation, fallback matching, and `AMBIGUOUS_ORIGIN_TARGET` errors still refresh live `status`.

### 2. In-place bulk worksheet write on `origin_edit_worksheet`
- Extended the existing `origin_edit_worksheet` tool (keeping the 12-tool MCP surface unchanged) with a native `originpro` `write_worksheet` bridge RPC:
  - Targets an existing workbook and worksheet by 1-based bounds-checked `sheet_index` and/or exact `sheet_name` (rejecting out-of-range indices, missing names, and conflicting pairs).
  - Never calls `newbook` or deletes/recreates the worksheet, preserving existing graph curve references.
  - Restores `page.active` around the read-only `_resolve_worksheet_target` sheet scan used for LabTalk-only edits.
  - Supports `start_row` (1-based) and `tail_policy` (`"clear_target_cols"` default, `"preserve_tail"`).
  - Handles Origin 2027's format-dependent `CPyColumn.SetData(data, start)` semantics across `DF_DOUBLE` (`0`), `DF_TEXT` (`1`), and `DF_TEXT_NUMERIC` (`9`):
    - `clear_target_cols` clamps target columns via native `CPyColumn.SetUpperBound(end_row_1based - 1)`, shrinking `maxrows` cleanly when no adjacent column is longer, leaving adjacent columns untouched, and avoiding literal `"--"` strings in `DF_TEXT` columns.
    - `preserve_tail` reads and merges existing rows after `start_row + rows_written - 1` before calling `SetData`, preventing silent tail truncation on `DF_TEXT` / `DF_TEXT_NUMERIC`.
  - Reads existing column format before building values so all-`None` writes into `DF_TEXT` columns write `""` instead of `math.nan`.
  - Rejects `bool` values in `WriteColumnSpec` (via Pydantic before-validators) and inside `EmbeddedOriginRuntime.write_worksheet` for direct RPC callers, plus rejects ragged lengths, duplicate target columns, and `±inf`.
  - Returns `sheet_name`, `rows_written`, `written_range`, and `endpoint_samples` (`first`, `mid`, `last`) across all written columns alongside existing column metadata.

### 3. Import sheet metadata and LabTalk error capture
- `origin_import_table` keeps Origin's filename-based worksheet tab naming and now reads back and returns actual `sheet_name`, `sheet_index`, and `sheet_count` from Origin (including sanitized names on non-ASCII CSV stems).
- Hardened `EmbeddedOriginRuntime.run_labtalk`:
  - Guards `old_redir` and `prev_z` as `int | None = None` / `str | None = None` so read failures never stick `type.redirection` at `2048` or overwrite `%Z` with `""`.
  - When `op.lt_exec()` raises a Python exception, captures partial `%Z` log, `active_window`, and `elapsed_ms`, restores state, and propagates those fields into `WireError.details` for `LABTALK_RUNTIME_ERROR`.
- Keeps whole-script `op.lt_exec()` execution. Read-only inspection and live probing on OriginPro 2027 (`10.40`) confirmed `originpro.lt_exec()` returns only a boolean and no documented native LabTalk error register or message-log variable exists.

## Upgrade requirement

`origin-mcp` **v0.5.0** and the embedded Windows Bridge (**v0.5.0**) must be upgraded **together** because of the new native `write_worksheet` RPC (wire protocol remains version `1`).

```sh
uv tool install --force git+https://github.com/crack-time/origin-mcp@v0.5.0
origin-mcp install-bridge --replace --auto-start --origin-user-files "<verified User Files Folder>"
```

Reopen Origin after upgrading the Bridge so running windows pick up v0.5.0.
Legacy LabTalk-only `origin_edit_worksheet` calls continue to work against a v0.4.0 Bridge; calling `write_columns` against an older Bridge returns a clear `INVALID_REQUEST` error instructing you to upgrade the Windows Bridge.

## Verification

- Offline checks: `ruff check .`, `ruff format --check .`, `mypy --strict src`, `git diff --check`, and `pytest -v` (82 passed, 3 live e2e skipped).
- Live OriginPro 2027 (`10.40`) scratch verification:
  - Mixed-version upgrade error verified against v0.4.0 Bridge.
  - `write_worksheet` verified across `DF_DOUBLE`, `DF_TEXT` (strings + `None`, all-`None`, numeric + `clear_target_cols`), and `DF_TEXT_NUMERIC`, preserving graph curve bindings and adjacent columns, shrinking `maxrows` cleanly, and preserving tails for `preserve_tail` at both `start_row=1` and `start_row>1`.
  - Verified inclusive `CPyColumn.GetData(row0, row0)` bounds, `wks.get_int("col{c}.type")` codes through columns `27`/`28` (`AA`/`AB`), special sheet names, `page.active` restoration, `origin_import_table` tab-name readback, default `type.redirection = 32768` restoration, UI-thread `status` skip in `for_target()`, 8/8 concurrent heartbeats succeeding, and `tests/e2e_origin_live.py --run-live-origin` (3 passed).
