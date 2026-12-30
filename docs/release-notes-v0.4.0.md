# origin-mcp v0.4.0 — Release draft (unpublished)

## Automatic Origin Bridge startup

The recommended v0.4.0 workflow is AI-assisted one-time installation/configuration:
install the matching MCP CLI, replace the Bridge runtime, register the correct Origin
User Files Folder via an explicit --auto-start, and configure the MCP client for
per-PID discovery. Future windows using that profile start the Bridge quietly.
Already-open Origin windows and projects are not closed, modified, or automatically
activated by the installer. Registration is intended for the next launch.

## Breaking changes / compatibility

- Stable v0.3.0 does not support the new installation and uninstall flow. Do not mix an
  older MCP with the automatic Bridge. Both the MCP package and embedded Bridge
  must be installed from the same v0.4.0 release. The wire protocol remains version 1.
- Automatic mode uses authenticated per-process registry discovery exclusively.
  Legacy fixed --handshake / ORIGIN_MCP_BRIDGE_HANDSHAKE client settings are
  incompatible with automatic startup; remove them during upgrade.
- The status pill is informational. The Gallery icon and manual toggle are removed
  entirely. Upgrade removes legacy origin-mcp Gallery registration and launch
  files, preserving other Apps. The public CLI status --stop option and
  MCP origin_status(stop_bridge=True) parameter are removed (breaking change).
  Only the full uninstall operation stops scoped Bridges; normal window closure
  cleans up its own handshake.
- Invalid ports are rejected before UI resource creation. Port 0 still requests
  a system-assigned port; valid occupied ports retain the ephemeral fallback.
- One installation per Windows user binds one Origin User Files Folder.
  Reinstalling for the same actual directory is supported; changing profiles
  requires complete uninstall first.
- Full removal replaces the separate startup opt-out. Use uninstall-bridge
  before removing the MCP client entry or package. The command revokes only
  the managed startup event, stops scoped Bridges, and removes the owned
  Gallery registration and App files. Sharing conflicts fail without replaying
  stale INI or Gallery registry snapshots; partial progress is reported.
  An acknowledged stop with a locked handshake records ownership for retry;
  changed registrations are retained with a diagnostic.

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
   for explicit opt-in.
   Keep currently open Origin windows and projects; if files are locked, report
   the blocker and retry later. Check mcp_version=0.4.0, bridge_version=0.4.0,
   auto_start=true and activation=next_origin_launch. Confirm bridge.ini reports version 0.4.0 and
   verify no legacy origin-mcp entry remains in OPXList.xml.
4. Launch Origin normally when convenient. Verify actual project paths and PIDs
   before writes; if the explicit target is missing, fail without fallback.
5. To uninstall, first run origin-mcp uninstall-bridge --origin-user-files PATH
   for the verified profile in the original client environment. Check each
   step and retry any partial failure before continuing. Then remove only the
   origin-mcp entry from the actual MCP client configuration and verify other
   services/settings remain. Finally use the original package manager (for uv
   tool, uv tool uninstall origin-mcp) and verify all three stages. Confirm on
   the next normal Origin launch that the Bridge no longer starts.

## Candidate verification (not release acceptance)

- WSL (Python 3.12): locked local source install and wheel build/install report
  origin-mcp 0.4.0; wheel metadata and embedded Bridge both match (earlier candidate).
  Latest uninstall candidate: Ruff lint, format, strict mypy, git diff --check and
  pytest passed on the single-profile / stop-retry candidate (74 passed, 3 skipped).
  The automatic-only candidate removes Gallery icon and toggle-specific tests;
  migration, ownership checks and startup hook coverage remain (73 passed, 3 skipped).
- Native Windows (Python 3.13): installed the built candidate wheel in a scratch
  target; actual Known Folder lookup, fresh 0.4.0 App and startup registration;
  replaced the real App generated from the existing v0.3.0 tag (Bridge 0.2.0)
  with the matching 0.4.0 App. Manifest and OPXList version verified, legacy pin
  rejected before migration, independent revocation passed with corrupt OPXList.
  Real Win32 message-only HWND and timer teardown after injected bind failure passed.
  Latest review fix: actual Win32 INI sharing conflict fails without replaying
  stale bytes; concurrent startup event preserved across explicit retry.
  Uninstall candidate: a real Win32 INI sharing lock prevented removal, preserved
  other events and the App, and a fresh retry removed the Bridge successfully.
- Windows and WSL: two real loopback 0.4.0 Bridges with mock Origin runtimes,
  explicit PID/path routing, missing explicit target refusal and single-owner
  handshake cleanup passed. No actual Origin project or user configuration was changed.
- WSL isolated temporary tool directory: actual uv tool install/uninstall of the
  candidate, scoped Bridge removal with a mock runtime, and removal of only the
  origin-mcp entry from a synthetic client configuration passed. This is not a
  real Origin cold-start or Gallery cache acceptance test.

Release acceptance still requires real isolated Origin cold-start / project
double-click, complete uninstall and relaunch, and multi-window owner-close
verification on Windows and both native/WSL clients. Do not publish before this
review gate passes. After independent review, the publisher merges the PR, waits
for main CI, creates v0.4.0, and verifies a fresh install from the actual tag in
Windows and WSL before declaring the release accepted. This draft creates no tag
or GitHub Release.
