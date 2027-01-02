# origin-mcp v0.7.0

This release unifies Bridge installation and upgrade through
`origin-mcp setup`, hardens multi-instance target selection and recovery, and
replaces OS-local advisory locking with a cross-OS NTFS/DrvFs lock file. The
wire protocol stays at version 1 and the server continues to expose the same
12 MCP tools with unchanged dependencies.

## Unified setup, upgrade, and recovery

- `origin-mcp setup --origin-user-files "<verified %Y>"` installs or refreshes
  the bundled Bridge runtime for the verified Origin User Files Folder and
  registers its auto-start handler.
- Upgrades stage runtime modules into an immutable owned
  `.origin-mcp-payload-<sha256>-<nonce>` directory inside
  `Origin MCP Bridge`, flush and `fsync` staged files, atomically switch
  `autostart_bridge.py`, and then atomically replace `bridge.ini`. An
  interruption at any publication step leaves a complete, launchable Bridge on
  disk.
- Custom ports configured in prior launchers (such as v0.6.0
  `autostart_bridge.py`) are preserved automatically in both the launcher and
  `bridge.ini`.
- Only proven installer-owned files are replaced or removed; user files (including
  a user-maintained `Launch.ogs` inside a modern `bridge.ini` App) are preserved
  across upgrades and retained on uninstall.
- Legacy Gallery cleanup keeps `OPXList.xml` as ownership evidence until all
  inventoried legacy artifacts (including listed `origin_mcp_bridge` modules) are
  retired, making retries after interruption idempotent.
- Truncated pre-change profile bindings on an existing modern App are recovered
  only when ownership is corroborated by `Origin.ini` or a complete quoted path
  prefix; ambiguous prefixes, mismatched profiles, and legacy `package.ini` Apps
  fail closed without modifying files.
- `installation_lock` uses an atomic `O_CREAT | O_EXCL` JSON token lock file
  (`.origin-mcp-setup.lock`) with `fsync`, token-verified release, fail-closed
  handling of empty/unreadable/invalid/cross-OS/cross-host locks, and ABA-immune
  reclaim for dead same-OS, same-host owners. This enforces mutual exclusion
  across all four WSL/Windows combinations (`WSL->WSL`, `Win->Win`, `WSL->Win`,
  `Win->WSL`).

## Target selection, safety, and diagnostics

- `origin-mcp doctor` and `origin_status` report verified and unverified
  candidates together, including `project_verified`, `connection_verified`,
  compatibility status, and candidate errors.
- Project selectors (full path, filename/stem, and suffix) require live project
  status from every plausible candidate and refuse with `AMBIGUOUS_ORIGIN_TARGET`
  when any active peer times out, is UI-blocked, is incompatible, is freshly
  malformed, or is unreadable (`PermissionError`). Unverified peers are listed in
  `unresolved_instances` with failure causes. Verifiably exited/replaced stale
  handshakes (`connection_refused`, `auth_failed`, `pid_mismatch`) do not block
  project resolution. Explicit `pid:<PID>` and `port:<PORT>` selectors continue
  to work when their target is verified.
- Session defaults preserve semantic scope: selecting by `pid:<PID>` or
  `port:<PORT>` pins the window (instance), whereas selecting by project name or
  path pins both the window and that verified project. After a project switch,
  omitted-target `origin_status`, `run_labtalk`, `eval_labtalk`, and
  `write_worksheet` calls refuse with `ORIGIN_TARGET_NOT_FOUND` until deliberate
  reselection or reopening the original project. The project guard runs inside
  the Bridge UI-thread callback.
- Heartbeat capability checks enforce required RPCs (`status`, `run_labtalk`,
  `eval_labtalk`, `write_worksheet`) and `project_guard` before tool execution.
- Pruning a stale handshake on `connection_refused` preserves the original
  diagnostic in `pruned_stale_details` and explicit `pid:<PID>` / `port:<PORT>`
  errors for the current `doctor` / `origin_status` call.

## Upgrade steps required

1. Upgrade **both** `origin-mcp` and the Windows Origin Bridge to `v0.7.0`:
   ```sh
   uv tool install --force git+https://github.com/crack-time/origin-mcp@v0.7.0
   origin-mcp setup --origin-user-files "<verified User Files Folder>"
   ```
2. Reconnect your MCP client so it loads the `v0.7.0` executable.
3. Restart Origin normally (sequentially if opening multiple windows) so the
   new `v0.7.0` Bridge loads via auto-start.
4. Run `origin-mcp doctor` in the MCP server's launch environment to confirm
   matching `v0.7.0` versions, `protocol_version: 1`, and `project_guard: true`.

## Verification scope

- Live-verified on OriginPro 2027 (10.40, Build 131, embedded Python 3.14) from
  WSL-to-Windows with backup/restore verification: upgrade from installed v0.5.0
  `bridge.ini`, idempotent retry, auto-start, `%Y`/`%@A`/untitled/Unicode
  `.opju`/legacy `.opj` readback, same-name ambiguity and full-path/suffix
  resolution, project-bound vs instance-bound session defaults, live busy and
  unreadable peer blocking, modal detection and stale-handshake pruning,
  `stop_bridge`, and FastMCP round-trip across import, edit, compose, list,
  inspect, preview, and export.
- Real NTFS/DrvFs probes verified cross-OS `installation_lock` mutual exclusion
  across `WSL->WSL`, `Win->Win`, `WSL->Win`, and `Win->WSL`, plus `SIGKILL` and
  `TerminateProcess` crash recovery and cross-OS refusal without stealing.
- Offline checks passed across `ruff`, `mypy --strict`, `pytest`, and exact-wheel
  interruption/startup verification (`payload`, `launcher`, `manifest`,
  `OPXList.xml`, and `binding`).
- Origin 2026 remains listed as supported; `v0.7.0` was live-verified on
  Origin 2027 only.
- When relying on auto-start for multiple windows, launch Origin instances
  sequentially (a simultaneous 11 ms launch was observed to skip auto-start on
  the first window without logging an error).

## Known non-blocking notes

- Older `.origin-mcp-payload-*` directories accumulate across repeated upgrades
  (tens of KB per generation) to keep already-running Origin processes safe and
  are removed together by `origin-mcp uninstall-bridge`.
- `auth_failed` stale-handshake pruning does not currently append to
  `pruned_stale_details`.
- Directly upgrading a legacy `package.ini` App (without `bridge.ini`) retains
  legacy files conservatively, so a later `uninstall-bridge` stops at
  `bridge_files` until those unowned legacy files are removed manually.
