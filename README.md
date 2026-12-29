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


## Optional: start the Bridge when Origin opens

Manual activation remains the default. If you explicitly prefer automatic activation,
find your Origin User Files Folder (enter `%Y=` in Origin's Script Window), save
your projects and close all Origin instances. Then run this once:

```powershell
origin-mcp install-bridge --replace --auto-start --origin-user-files "C:\path\to\User Files"
```

The installer registers a separate Origin startup event handler in that profile's
`Origin.ini`; it does not replace `OEvents.ogs` or unrelated event registrations.
On successful startup compilation the handler queues the Bridge on Origin's UI
thread when idle. Each instance starts quietly with its own per-PID authenticated
loopback registry, and closing that Origin instance cleans it up. The MCP client
still needs its usual `origin-mcp serve` configuration and must explicitly select
a target when multiple Origin instances are connected. In automatic mode the
floating pill is informational and the Gallery button does not toggle the live
Bridge off. No extra manual reconnect control is added. Startup failures are
logged in `bridge.log` without a pop-up.

You may pass the Windows path or its WSL equivalent. Automatic mode always uses
per-PID discovery, not a fixed legacy handshake. Reinstalling with `--replace`
alone leaves the startup registration unchanged. To opt out, close Origin and
run the same command with `--no-auto-start` in place of `--auto-start`. This
removes only the managed startup handler and returns to manual activation next
time Origin starts.

Origin's supported startup event mechanism:
[On Starting or Exiting Origin](https://docs.originlab.com/labtalk/guide/on-starting-origin/).
