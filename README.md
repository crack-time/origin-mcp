# origin-mcp

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">中文</a>
</p>

<p align="center">
  <img src="assets/readme-cover.jpg" alt="" width="600">
</p>

Clean-room, publication-grade **Origin / OriginPro (2026/2027) MCP server** and **Windows embedded single-toggle bridge App (`Origin MCP Bridge`)**, engineered for deterministic scientific plotting in both **Native Windows (Win-to-Win)** and **WSL-to-Windows (WSL-to-Win)** setups.

## First install (recommended)

Paste this into an AI coding assistant that can run local commands.

```text
Deploy origin-mcp on this machine. Identify my MCP client and where it launches stdio servers (Windows or WSL). Ask if unclear.
In that environment, install missing Git, uv and Python 3.11+ where possible. Ensure the tool directory is on PATH and run these commands.
uv tool install git+https://github.com/crack-time/origin-mcp@v0.3.0
origin-mcp install-bridge --replace
Check the installer's ok result, Launch.ogs under app_dir and the Origin MCP Bridge entry in opx_list_path.
Merge origin-mcp serve into the client's actual config format, preserving other settings. Read it back and verify the executable resolves for the client.
Run origin-mcp doctor and report version, runtime mode and paths. BRIDGE_UNREACHABLE is expected before activation.
Never close or restart Origin or enable the bridge, even for tests. If needed, tell me to refresh the gallery or save open projects before restarting Origin myself.
I choose whether to click Origin MCP Bridge in the Apps Gallery of each window.
Only after I enable it, you may check connectivity with read-only origin-mcp status.
```


## Unreleased candidate feature: optional automatic Bridge startup

**Not available in stable v0.3.0.** The stable installation instructions above
remain valid. Do not pass `--auto-start` or `--no-auto-start` to v0.3.0. For
candidate testing, install the MCP CLI from the candidate checkout and use
that same version to replace the Windows Bridge App. After release, install
both halves from the same release.

### Recommended candidate installation: hand this to your AI once

The following prompt is for a reviewed, matching **unreleased candidate checkout**,
not the v0.3.0 package. After setup, simply open Origin normally.

```text
Install and configure the reviewed origin-mcp candidate on this machine.
Identify the actual MCP client and the environment where it launches stdio.
Install the MCP CLI from the reviewed candidate checkout in that environment:\nuv tool install --force "<candidate checkout path>".
Identify the intended Windows Origin User Files Folder (%Y) and Apps directory (%@A).
Use the verified profile; ask if ambiguous, do not guess a different user's profile.
Inspect only the origin-mcp client entry, remove legacy --handshake and
ORIGIN_MCP_BRIDGE_HANDSHAKE args/env (including inherited values), and preserve
other settings. Configure origin-mcp serve and verify its executable resolves.
Install the matching Bridge with origin-mcp install-bridge --replace --auto-start
--origin-user-files "<verified User Files Folder>".
Check the result, registration, directory and event file. Report the installed
version, candidate commit, profile, auto_start=true and activation=next_origin_launch.
Do not close or restart Origin, enable a Bridge in a current window, or save
or alter an open project. If files are locked, report the specific blocker.
The registration applies to future Origin windows of this profile. If Origin is
already open, explain that auto-start takes effect the next time it opens.
Before future writes, verify the intended project and explicit PID/target.
If the explicit target is unavailable, do not fall back to another window.
```

### Installation and upgrade details (manual fallback is optional)

1. Install the matching new MCP CLI in the environment launching the MCP server
   (native Windows or WSL). Preserve any running Origin window and unsaved project.
2. For deliberately manual mode only, on a clean installation run `origin-mcp install-bridge`; on upgrade run
   `origin-mcp install-bridge --replace`. Neither creates or enables a startup
   registration. An existing explicit opt-in is preserved during upgrades; revoke
   it using the opt-out below.
3. In the MCP client's actual configuration, locate only the origin-mcp entry.
   Preserve its executable and unrelated args/env/settings. Remove
   `--handshake <path>` (or `--handshake=<path>`) from args and
   `ORIGIN_MCP_BRIDGE_HANDSHAKE` from env, including inherited Windows/WSL
   environment variables. Restart the MCP client so `origin-mcp serve` uses
   per-PID discovery. `origin-mcp doctor` and the server's stderr warn when a
   fixed handshake is detected. Do not delete other instances' handshake files.
   Legacy fixed handshake remains a Gallery-only legacy mode, not an automatic mode.
4. In manual mode only, the user opens the intended Origin window and clicks the
   Origin MCP Bridge Gallery icon. The recommended explicit opt-in needs no click. Verify its project path and PID with `origin_status` before
   acting, even if only one Bridge is discovered: other Origin windows may not have
   a Bridge. With multiple instances, specify the correct `target` or explicitly select it.

### Explicit opt-in for future Origin windows

Find the intended Origin profile's User Files Folder (enter `%Y=` in its Script
Window) and confirm its Apps directory via `%@A=`. Using the matching candidate installer only:

```powershell
origin-mcp install-bridge --replace --auto-start --origin-user-files "C:\path\to\User Files"
```

The registration affects **all subsequent Origin windows using that User Files
Folder**. It requires Origin's actual per-user LocalApplicationData/OriginLab/Apps
directory; incompatible `--apps-dir` or `ORIGIN_MCP_APPS_DIR` overrides are rejected
before registration. Other Origin.ini/OEvents.ogs entries are preserved. If Origin
is already open, the registration takes effect at the next launch; it never closes,
restarts or enables the current window. Report any locked files instead of forcing
a refresh. Each window starts quietly on the UI thread and uses an authenticated per-PID registry;
closing one Origin window removes only its own handshake. In automatic mode the
floating pill is informational and the Gallery button does not toggle it off.

To deliberately stop a current Bridge through MCP, use
`origin_status(target="pid:<pid>", stop_bridge=True)` after verifying the target.
The same process will not automatically restart it. Clicking the Gallery icon again
starts a normal manual Bridge; the next Origin process using the enabled profile
can automatically start again.

### Revoke without reinstalling

Execute the configuration-only revocation without closing the current project:

```powershell
origin-mcp install-bridge --no-auto-start --origin-user-files "C:\path\to\User Files"
```

This removes just the managed startup registration, independently of App refresh
or OPXList.xml. `auto_start: false` and `app_refreshed: false` confirm a config-only
revocation. If the event file is locked or unrecognized, `startup_event_retained: true`
reports it was retained but is no longer registered. Revocation does not stop a live
Bridge; use an explicitly targeted stop if needed. Future windows return to manual activation.

See [draft release and migration notes](docs/release-notes-next.md) for version
compatibility and breaking changes.

Origin's supported mechanism:
[On Starting or Exiting Origin](https://docs.originlab.com/labtalk/guide/on-starting-origin/).
