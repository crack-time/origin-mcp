# origin-mcp

<p align="center">
  <strong>English</strong> · <a href="README.zh-CN.md">中文</a>
</p>

<p align="center">
  <img src="assets/readme-cover.jpg" alt="" width="600">
</p>

Clean-room, publication-grade **Origin / OriginPro (2026/2027) MCP server** and **Windows embedded automatic Bridge (`Origin MCP Bridge`)**, engineered for deterministic scientific plotting in both **Native Windows (Win-to-Win)** and **WSL-to-Windows (WSL-to-Win)** setups.

## Install v0.5.1 (recommended)

Paste the following into an AI assistant that can install tools locally. The AI
installs and configures both components once. Afterward, opening Origin
automatically starts its Bridge, without an Apps Gallery click.

> The tag-based command is for the published v0.5.1 release. Before the tag is
> created, test from the reviewed local checkout using
> `uv tool install --force "<checkout path>"` in the client's launch environment.
> Install the MCP and Bridge from the same version.

```text
Install origin-mcp v0.5.1 on this machine and enable automatic Bridge startup.
Identify my MCP client and where it launches stdio servers (Windows or WSL).
Install missing Git, uv and Python 3.11+ where possible, ensure PATH resolves
the installed executable, and run in that environment:
uv tool install --force git+https://github.com/crack-time/origin-mcp@v0.5.1
origin-mcp --version

Identify the intended Windows Origin User Files Folder (%Y) and Apps directory (%@A).
Ask if the profile is ambiguous; do not guess another user's directory.
One Windows user can bind one User Files Folder. If already bound to another,
complete the original uninstall before switching.
Inspect the origin-mcp entry in my actual MCP client configuration. Remove any
legacy --handshake <path> or --handshake=<path> argument and
ORIGIN_MCP_BRIDGE_HANDSHAKE environment variable (including inherited Windows/WSL
values). Preserve other args, environment and unrelated client settings.
Configure origin-mcp serve with per-PID discovery; read back and verify its path.

Using the same installed version, run this as ONE command with the verified path:
origin-mcp install-bridge --replace --auto-start --origin-user-files "<verified User Files Folder>"
Check ok=true, mcp_version=0.5.1, bridge_version=0.5.1, auto_start=true,
activation=next_origin_launch, the event file and bridge.ini. Verify no old
origin-mcp Gallery registration or manual launch files remain.
Run origin-mcp doctor; verify the expected Bridge version is 0.5.1.
BRIDGE_UNREACHABLE (or an old already-running Bridge) is expected until the next launch.
Do not close/restart Origin, save or alter an open project, or manually activate
its current Bridge. If files are locked, report the blocker instead of forcing a restart.
Tell me which profile was registered. New Origin windows using that profile
start their Bridge automatically; if Origin is already open it takes effect next time.
When connected, verify the intended project's path and PID before writing.
If an explicit target is unavailable, report the error rather than falling back.
```

## How it works

The recommended installation opts in with `--auto-start`; MCP and the embedded
Windows Bridge are normally installed from v0.5.1. Origin starts a Bridge in each new window
using the registered User Files Folder after startup, on its UI thread when idle.
Existing Origin.ini settings and other startup handlers are preserved.
The installer checks the actual per-Windows-user LocalApplicationData/OriginLab/Apps
directory and rejects inconsistent `--apps-dir` or `ORIGIN_MCP_APPS_DIR` overrides
before registration. Closing one window clears only its own handshake; the
automatic floating pill is informational. No Gallery icon or manual toggle is
installed. Upgrades remove old origin-mcp Gallery registrations and files,
without changing unrelated Apps. The recorded installation binding
allows repeated installation for the same directory only. Status is read-only;
there is no public Bridge pause command.

## Upgrade from an older installation

Install the matching v0.5.1 MCP CLI first (the command above replaces the previous
tool), remove the old fixed-handshake arguments/environment from the client
configuration without changing other entries, and replace the old Bridge runtime using
`install-bridge --replace --auto-start` and the verified User Files Folder path.
Automatic Bridge startup supports per-PID discovery only; v0.3.0 and its older
Bridge did not support this workflow. When upgrading from v0.4.0, reinstall the
Windows Bridge and reopen Origin so the native `write_worksheet` RPC is available.
When upgrading from v0.5.0 to v0.5.1, no new Bridge RPC was added: an existing
v0.5.0 Windows Bridge remains wire-compatible with `origin-mcp v0.5.1`, so reinstalling
the Bridge alongside v0.5.1 is optional. Do not use a pinned legacy handshake or
delete another instance's registry file. `origin-mcp doctor` and the server
stderr identify detectable fixed-handshake configuration.

## Uninstall v0.5.1

Give this prompt to the AI that configured your MCP client:

```text
Completely uninstall origin-mcp v0.5.1 from my machine.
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

See [typed plotting](docs/typed-plotting.md) for structured `plot_kind` options
(`line`, `scatter`, `line_symbol`, `column`, `bar`, `area`, `histogram`, `box`, and
pre-binned `polar_bar` rose charts with optional reference circles and independent
angular/radial tick styling).

See the [v0.5.1 release notes](docs/release-notes-v0.5.1.md) for additive graph
inspection, new LabTalk guards, and OriginPro 2027 trap documentation. Earlier notes are
in [v0.5.0 release notes](docs/release-notes-v0.5.0.md) and
[v0.4.0 release notes](docs/release-notes-v0.4.0.md). The event mechanism is
documented by [OriginLab](https://docs.originlab.com/labtalk/guide/on-starting-origin/).
