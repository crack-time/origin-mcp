# origin-mcp

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">中文</a>
</p>

<p align="center">
  <img src="assets/readme-cover.jpg" alt="origin-mcp with line, bar and doughnut charts" width="600">
</p>

Clean-room, publication-grade **Origin / OriginPro (2026/2027) MCP server** and **Windows embedded single-toggle bridge App (`Origin MCP Bridge`)**, engineered for deterministic scientific plotting in both **Native Windows (Win-to-Win)** and **WSL-to-Windows (WSL-to-Win)** setups.

## First install (recommended)

Paste this into an AI coding assistant that can run local commands.

```text
Deploy origin-mcp on this machine. Identify my MCP client and where it launches stdio servers (Windows or WSL). Ask if unclear.
In that environment, install missing Git, uv and Python 3.11+ where possible. Ensure the tool directory is on PATH and run these commands.
uv tool install git+https://github.com/crack-time/origin-mcp@v0.2.0
origin-mcp install-bridge --replace
Check the installer's ok result, Launch.ogs under app_dir and the Origin MCP Bridge entry in opx_list_path.
Merge origin-mcp serve into the client's actual config format, preserving other settings. Read it back and verify the executable resolves for the client.
Run origin-mcp doctor and report version, runtime mode and paths. BRIDGE_UNREACHABLE is expected before activation.
Never close or restart Origin or enable the bridge, even for tests. If needed, tell me to refresh the gallery or save open projects before restarting Origin myself.
I choose whether to click Origin MCP Bridge in the Apps Gallery of each window.
Only after I enable it, you may check connectivity with read-only origin-mcp status.
```
