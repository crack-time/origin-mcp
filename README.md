# origin-mcp

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">中文</a>
</p>

<p align="center">
  <img src="assets/readme-cover.jpg" alt="" width="600">
</p>

Clean-room, publication-grade **Origin / OriginPro (2026/2027) MCP server** and **Windows embedded automatic Bridge (`Origin MCP Bridge`)**, engineered for deterministic scientific plotting in both **Native Windows (Win-to-Win)** and **WSL-to-Windows (WSL-to-Win)** setups.

## Install or update

Run these commands where your MCP client launches servers (Windows or WSL).
With Git and uv installed, install the release tagged `v0.7.0` (or replace
`v0.7.0` with a later release tag that includes `setup`). For a local
candidate, use `uv tool install --force "<checkout path>"` as the first
command.

In the intended Origin profile, open the **Script Window**, type `%Y=` and
press Enter to get the User Files Folder. Use that path below. If Origin or
the installer asks you to confirm the Apps directory, type `%@A=` in the
same window.

```sh
uv tool install --force git+https://github.com/crack-time/origin-mcp@v0.7.0
origin-mcp setup --origin-user-files "<verified User Files Folder>"
```

Configure a single `origin-mcp` stdio server in your MCP client. Set its
command to the installed `origin-mcp` executable and its arguments to
`serve`. On updates, reuse that entry. If migrating from fixed-handshake
mode, remove only the old `--handshake` argument and
`ORIGIN_MCP_BRIDGE_HANDSHAKE` setting from the client and its launch
environment. Preserve the other arguments, environment, and settings.
Reconnect the MCP client to load the updated executable.

`setup` installs the Bridge bundled with that MCP release and registers its
startup handler for the verified profile. The Bridge loads at the next
normal Origin launch. If Origin is open, continue working and let the update
take effect the next time you open Origin. The startup handler needs no
Gallery click. Each Windows user can bind one User Files Folder. Origin 2026
remains listed as supported; v0.7.0 was live-verified on Origin 2027 only.
When relying on auto-start for multiple windows, launch Origin instances
sequentially (a simultaneous 11 ms launch was observed to skip the first
window). If setup is interrupted or files are locked, resolve the reported
error and rerun the same setup command for that folder.

### Check your connection

After Origin loads the Bridge on its next normal launch, run
`origin-mcp doctor` with the MCP server's environment settings. It
reports the selected PID, live project, versions, and protocol. If multiple
windows are listed, run `origin-mcp doctor --target pid:<PID>` and pass the
same target to MCP tools, or set a session default with
`origin_status(target="pid:<PID>", select=True)`. Selecting by `pid:<PID>` or
`port:<PORT>` pins that window, whereas selecting by project name or path pins
both the window and that verified project until you reselect or reopen it. If
the selected window becomes unavailable, retry that window or explicitly select
another.
If doctor reports a required
update, use the instructions in its error to install matching components
before continuing.

## Uninstall v0.7.0

Give this prompt to the AI that configured your MCP client:

```text
Completely uninstall origin-mcp v0.7.0 from my machine.
Identify the actual installation method, MCP client configuration and Windows
Origin User Files Folder (%Y) and Apps directory (%@A). Confirm the target
profile and any other profiles sharing that Apps directory; do not guess.
Use the same Windows/WSL environment and registry/temp settings as installation.
Do not close Origin, save projects, stop unrelated Bridges, or delete any other
MCP service, App or configuration.

1. While the origin-mcp CLI is still available, run:
origin-mcp uninstall-bridge --origin-user-files "<verified User Files Folder>"
If necessary pass --apps-dir "<verified Apps directory>". Remove only the
managed startup registration, startup handler, any legacy Gallery entry and Bridge files;
stop only Bridges whose actual %Y and %@A match the target. Inspect the JSON
steps and ok=true. On any failure, report which steps succeeded and failed,
preserve the CLI and client entry, resolve the blocker and retry the same
command. Never force a restart or remove unrelated files.
2. Only after Bridge cleanup succeeds, remove the exact origin-mcp service
entry from the actual MCP client configuration (preserve every other service
and setting). Read back the configuration and restart only the MCP session
if necessary. If this fails, keep the CLI and report the partial result.
3. Uninstall the MCP package using its original installation method. For uv tool:
uv tool uninstall origin-mcp
Verify the tool is absent (uv tool list and executable resolution in the
original environment), the MCP entry is gone, and the Bridge files and startup
and Gallery registrations are absent. Report each step.
At the next normal Origin launch, verify no Bridge starts for that profile.
```

Apps are shared by Origin profiles of the same Windows user. A connected
different profile using the same directory, or an unreachable registry entry
that prevents safe scope verification, blocks cleanup; resolve it before
retrying. Uninstallation does not remove Origin or its projects. If an open
Gallery still caches a legacy icon, verify it disappears on the next normal launch, without
forcing Origin to close. A locked INI or Gallery registry fails without
replaying stale content. A retained handler or unknown App file is reported
as incomplete, not silently deleted. If a stopped Bridge handshake remains locked,
unlock it and retry; only the recorded, unchanged handshake can be removed.

See [structured plotting](docs/typed-plotting.md) for native XY and univariate
types, pre-binned polar bar charts, virtual-matrix heatmaps, colormap editing,
and font-preserving canvas resize.

See the [v0.7.0 release notes](docs/release-notes-v0.7.0.md) for unified
setup, cross-OS installation locking, and target-safety changes. Earlier notes
are in [v0.6.0](docs/release-notes-v0.6.0.md),
[v0.5.1](docs/release-notes-v0.5.1.md),
[v0.5.0](docs/release-notes-v0.5.0.md), and
[v0.4.0](docs/release-notes-v0.4.0.md).
The startup event mechanism is documented by
[OriginLab](https://docs.originlab.com/labtalk/guide/on-starting-origin/).
