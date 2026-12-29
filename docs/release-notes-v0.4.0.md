# origin-mcp v0.4.0 — Release draft (unpublished)

## Automatic Origin Bridge startup

The recommended v0.4.0 workflow is AI-assisted one-time installation/configuration:
install the matching MCP CLI, replace the Bridge App, register the correct Origin
User Files Folder via an explicit --auto-start, and configure the MCP client for
per-PID discovery. Future windows using that profile start the Bridge quietly.
Ordinary installation without this flag does not create a startup registration.
Already-open Origin windows and projects are not closed, modified, or automatically
activated by the installer. Registration is intended for the next launch.

## Breaking changes / compatibility

- Stable v0.3.0 does not support --auto-start or --no-auto-start. Do not mix an
  older MCP with the candidate automatic Bridge. Both the MCP package and embedded Bridge now identify as v0.4.0; install them
  from this same release. The existing wire protocol remains version 1.
- Automatic mode uses authenticated per-process registry discovery exclusively.
  Legacy fixed --handshake / ORIGIN_MCP_BRIDGE_HANDSHAKE client settings are
  incompatible with automatic mode. Legacy manual Gallery use is unchanged.
- In automatic mode the status pill is informational; the Gallery button does
  not stop an active automatic Bridge. Explicit target-specific RPC stop is
  available, and a stopped process does not automatically restart the Bridge.
  A deliberate Gallery click starts manual mode; subsequent Origin launches
  retain the explicit profile opt-in.
- Invalid ports are rejected before UI resource creation. Port 0 still requests
  a system-assigned port; valid occupied ports retain the ephemeral fallback.
- --no-auto-start removes the registration independently of App refresh, even
  if OPXList.xml is broken. Locked/unrecognized event files are reported and
  retained but unregistered.

## Migration from the previous stable release

1. Install the matching v0.4.0 MCP package in the client's actual Windows/WSL
   environment:

   ```sh
   uv tool install --force git+https://github.com/crack-time/origin-mcp@v0.4.0
   origin-mcp --version
   ```

   This command is for the published tag. Before release use
   `uv tool install --force "<reviewed checkout path>"` and verify the candidate locally.
2. Inspect the existing origin-mcp entry. Remove --handshake and its value (or
   --handshake=...) from args; remove ORIGIN_MCP_BRIDGE_HANDSHAKE from env and
   inherited Windows/WSL environments. Keep other client settings; do not delete
   other running Origin instances' handshake files. Configure origin-mcp serve
   and restart only the MCP client/session, not Origin.
3. Verify the intended Origin User Files Folder (%Y) and Apps directory (%@A).
   Run origin-mcp install-bridge --replace --auto-start --origin-user-files PATH
   for explicit opt-in. Use --replace alone for manual Gallery activation.
   Keep currently open Origin windows and projects; if files are locked, report
   the blocker and retry later. Check mcp_version=0.4.0, bridge_version=0.4.0,
   auto_start=true and activation=next_origin_launch. Confirm package.ini and
   OPXList.xml both report the Bridge version 0.4.0.
4. Launch Origin normally when convenient. Verify actual project paths and PIDs
   before writes; if the explicit target is missing, fail without fallback.
5. To revoke for future windows, use origin-mcp install-bridge --no-auto-start
   --origin-user-files PATH; no App refresh is required.

## Candidate verification (not release acceptance)

- WSL (Python 3.12): locked local source install and wheel build/install report
  origin-mcp 0.4.0; wheel metadata and embedded Bridge both match. Ruff lint,
  format, strict mypy, git diff --check, and pytest passed (59 passed, 3 skipped).
- Native Windows (Python 3.13): installed the built candidate wheel in a scratch
  target; actual Known Folder lookup, fresh 0.4.0 App and startup registration;
  replaced the real App generated from the existing v0.3.0 tag (Bridge 0.2.0)
  with the matching 0.4.0 App. Manifest and OPXList version verified, legacy pin
  rejected before migration, independent revocation passed with corrupt OPXList.
  Real Win32 message-only HWND and timer teardown after injected bind failure passed.
- Windows and WSL: two real loopback 0.4.0 Bridges with mock Origin runtimes,
  explicit PID/path routing, missing explicit target refusal and single-owner
  handshake cleanup passed. No actual Origin project or user configuration was changed.

Release acceptance still requires real isolated Origin cold-start / project
double-click, profile revocation and relaunch, and multi-window owner-close
verification on Windows and both native/WSL clients. Do not publish before this
review gate passes. After independent review, the publisher merges the PR, waits
for main CI, creates v0.4.0, and verifies a fresh install from the actual tag in
Windows and WSL before declaring the release accepted. This draft creates no tag
or GitHub Release.
