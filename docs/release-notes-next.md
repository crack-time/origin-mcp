# Next release (draft; not published)

## Automatic Origin Bridge startup

The recommended candidate workflow is AI-assisted one-time installation/configuration:
install the matching MCP CLI, replace the Bridge App, register the correct Origin
User Files Folder via an explicit --auto-start, and configure the MCP client for
per-PID discovery. Future windows using that profile start the Bridge quietly.
Ordinary installation without this flag does not create a startup registration.
Already-open Origin windows and projects are not closed, modified, or automatically
activated by the installer. Registration is intended for the next launch.

## Breaking changes / compatibility

- Stable v0.3.0 does not support --auto-start or --no-auto-start. Do not mix an
  older MCP with the candidate automatic Bridge. Both components must come from
  the same new release when published.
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

1. Install the matching newer MCP package in the client's actual Windows/WSL
   environment. Until release, use the reviewed candidate checkout, not v0.3.0.
2. Inspect the existing origin-mcp entry. Remove --handshake and its value (or
   --handshake=...) from args; remove ORIGIN_MCP_BRIDGE_HANDSHAKE from env and
   inherited Windows/WSL environments. Keep other client settings; do not delete
   other running Origin instances' handshake files. Configure origin-mcp serve
   and restart only the MCP client/session, not Origin.
3. Verify the intended Origin User Files Folder (%Y) and Apps directory (%@A).
   Run origin-mcp install-bridge --replace --auto-start --origin-user-files PATH
   for explicit opt-in. Use --replace alone for manual Gallery activation.
   Keep currently open Origin windows and projects; if files are locked, report
   the blocker and retry later. Check auto_start=true and activation=next_origin_launch.
4. Launch Origin normally when convenient. Verify actual project paths and PIDs
   before writes; if the explicit target is missing, fail without fallback.
5. To revoke for future windows, use origin-mcp install-bridge --no-auto-start
   --origin-user-files PATH; no App refresh is required.

## Candidate verification (not release acceptance)

- WSL: full offline suite, lint, format, strict typing and diff checks.
- Native Windows: actual Known Folder lookup; scratch fresh installation, legacy
  replacement, mismatch rejection and config-only revocation with broken OPXList;
  real Win32 message-only HWND/timer teardown after injected bind failure.
- Windows and WSL: two real loopback Bridges with mock Origin runtimes, explicit
  PID/path selection, missing explicit target refusal, and single-owner handshake
  cleanup. No actual Origin project or user configuration was changed.

Release acceptance still requires real isolated Origin cold-start / project
double-click, profile revocation and relaunch, and multi-window owner-close
verification on Windows and both native/WSL clients. Do not publish before this
review gate passes.
