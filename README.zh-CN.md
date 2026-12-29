# origin-mcp

<p align="center">
  <a href="README.md">English</a> · <strong>中文</strong>
</p>

<p align="center">
  <img src="assets/readme-cover.jpg" alt="" width="600">
</p>

从零设计、面向论文发表级的 **Origin / OriginPro (2026/2027) MCP 服务器**与 **Windows 内置自启动桥接应用（`Origin MCP Bridge`）**，专为 **原生 Windows（Win-to-Win）** 与 **WSL-to-Windows（WSL-to-Win）** 环境下的确定性科研绘图打造。

## 安装 v0.4.0（推荐）

把以下提示词交给能够运行本机命令的 AI。AI 一次完成 MCP、Bridge 安装和配置；
以后用户正常打开 Origin，Bridge 随窗口自动启动，无需点击 Apps Gallery。

> 下方按标签安装的命令适用于正式发布的 v0.4.0。标签创建前，从已审查的本地
> 工作区执行 `uv tool install --force "<工作区路径>"` 验证候选包，不要尝试尚未创建的标签。
> MCP 和 Bridge 必须来自同一版本。

```text
为我安装 origin-mcp v0.4.0，并开启 Bridge 自启动。
识别实际 MCP 客户端以及 stdio 服务运行的环境（Windows 或 WSL）。
在该环境安装缺少的 Git、uv 和 Python 3.11+，确保 PATH 解析到安装的可执行文件，
然后执行：
uv tool install --force git+https://github.com/crack-time/origin-mcp@v0.4.0
origin-mcp --version

核实目标 Windows Origin 的 User Files Folder（%Y）和实际 Apps 目录（%@A）。
若配置文件不明确，询问我，不要猜测其他用户的目录。
检查实际 MCP 客户端中 origin-mcp 的配置，仅去掉旧 --handshake <path> 或
--handshake=<path> 参数及 ORIGIN_MCP_BRIDGE_HANDSHAKE 环境变量（含 Windows/WSL
继承值），保留其他参数、环境和无关配置。
配置 origin-mcp serve 使用按 PID 发现，回读配置并验证可执行文件。

使用同一次安装的新版 MCP 执行此完整命令（替换为已核实的目录）：
origin-mcp install-bridge --replace --auto-start --origin-user-files "<已核实的 User Files Folder>"
核对 ok=true、mcp_version=0.4.0、bridge_version=0.4.0、auto_start=true、
activation=next_origin_launch，以及启动事件、package.ini 和 OPXList.xml 注册项。
运行 origin-mcp doctor，核对预期 Bridge 版本 0.4.0。
下次打开 Origin 之前如果 BRIDGE_UNREACHABLE，或仍有旧 Bridge 实例运行，属于预期。
不要关闭或重启 Origin，不保存、修改正在打开的项目，不手动启动当前窗口的 Bridge。
遇到文件锁定时，报告具体阻塞，不要强制重启。
告知我注册的配置文件。今后使用该配置打开 Origin 窗口将自动启动 Bridge；如果 Origin
当前已经打开，下次打开时生效。
绘图写入前确认目标项目的路径及 PID；显式目标不可用应报错，不得回退到其他窗口。
```

## 工作方式

推荐安装显式传入 `--auto-start`，MCP 和 Windows 内嵌 Bridge 都须为 v0.4.0。
使用已注册 User Files Folder 新打开的 Origin 窗口，启动完成后在 UI 空闲时静默开启
Bridge，保留 Origin.ini 和其他启动事件。安装器核对当前 Windows 用户实际使用的
LocalApplicationData/OriginLab/Apps 目录，不一致的 `--apps-dir` 或
`ORIGIN_MCP_APPS_DIR` 在注册前报错。各窗口使用按 PID 隔离的认证握手；
关闭一个窗口只清理该窗口的握手。自动模式下浮标仅显示状态。

## 从旧版替换升级

先按上方命令将 MCP 替换为 v0.4.0，移除客户端遗留固定握手参数和环境变量而保留其余设置，
再用 `install-bridge --replace --auto-start` 和核实的 User Files Folder 路径替换旧 App。
自启动仅支持按 PID 发现；v0.3.0 及旧 Bridge 不支持该流程。不要使用旧固定握手配置，
也不要删除其他运行实例的握手文件。`origin-mcp doctor` 和服务启动 stderr 会提示
检测到的固定握手配置。

普通安装未传 `--auto-start` 不会新增启动项，普通升级保留已有显式授权。
若有意选择手动模式，可只用 `--replace` 安装，然后点击选定窗口的 Apps Gallery 图标。

## 停止或撤销自启动

需要停止一个正在运行的 Bridge 时，核实目标项目并调用
`origin_status(target="pid:<pid>", stop_bridge=True)`。同一进程不会自动重连；
用户主动点击 Gallery 图标可开启手动 Bridge。只要该配置仍启用，下一次打开 Origin
仍会自动启动。

撤销后续窗口的自启动，执行：

```powershell
origin-mcp install-bridge --no-auto-start --origin-user-files "C:\path\to\User Files"
```

此操作独立于 App 刷新或重新安装，不关闭 Origin，不停止当前运行的 Bridge。
`auto_start: false` 与 `app_refreshed: false` 表示已撤销注册，即使 OPXList.xml 损坏也可执行。
如果事件文件无法确认归属或被锁定，`startup_event_retained: true` 表示保留文件但已取消注册；
不影响用户其他启动事件。

兼容性、升级步骤与待完成的发布验收参见 [v0.4.0 Release 说明草稿](docs/release-notes-v0.4.0.md)。
Origin 官方事件机制：[On Starting or Exiting Origin](https://docs.originlab.com/labtalk/guide/on-starting-origin/)。
