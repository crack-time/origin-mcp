# origin-mcp

<p align="center">
  <a href="README.md">English</a> · <strong>中文</strong>
</p>

<p align="center">
  <img src="assets/readme-cover.jpg" alt="" width="600">
</p>

从零设计、面向论文发表级的 **Origin / OriginPro (2026/2027) MCP 服务器**与 **Windows 内置自启动桥接（`Origin MCP Bridge`）**，专为 **原生 Windows（Win-to-Win）** 与 **WSL-to-Windows（WSL-to-Win）** 环境下的确定性科研绘图打造。

## 安装 v0.5.1（推荐）

把以下提示词交给能够运行本机命令的 AI。AI 一次完成 MCP、Bridge 安装和配置；
以后用户正常打开 Origin，Bridge 随窗口自动启动，无需点击 Apps Gallery。

> 下方按标签安装的命令适用于正式发布的 v0.5.1。标签创建前，从已审查的本地
> 工作区执行 `uv tool install --force "<工作区路径>"` 验证候选包，不要尝试尚未创建的标签。
> 建议 MCP 和 Bridge 使用同一版本。

```text
为我安装 origin-mcp v0.5.1，并开启 Bridge 自启动。
识别实际 MCP 客户端以及 stdio 服务运行的环境（Windows 或 WSL）。
在该环境安装缺少的 Git、uv 和 Python 3.11+，确保 PATH 解析到安装的可执行文件，
然后执行：
uv tool install --force git+https://github.com/crack-time/origin-mcp@v0.5.1
origin-mcp --version

核实目标 Windows Origin 的 User Files Folder（%Y）和实际 Apps 目录（%@A）。
若配置文件不明确，询问我，不要猜测其他用户的目录。
同一个 Windows 用户只绑定一个 User Files Folder；若已绑定其他目录，先完整卸载原安装。
检查实际 MCP 客户端中 origin-mcp 的配置，仅去掉旧 --handshake <path> 或
--handshake=<path> 参数及 ORIGIN_MCP_BRIDGE_HANDSHAKE 环境变量（含 Windows/WSL
继承值），保留其他参数、环境和无关配置。
配置 origin-mcp serve 使用按 PID 发现，回读配置并验证可执行文件。

使用同一次安装的新版 MCP 执行此完整命令（替换为已核实的目录）：
origin-mcp install-bridge --replace --auto-start --origin-user-files "<已核实的 User Files Folder>"
核对 ok=true、mcp_version=0.5.1、bridge_version=0.5.1、auto_start=true、
activation=next_origin_launch、启动事件和 bridge.ini。确认旧 origin-mcp Gallery 注册
及手动启动文件均已移除。
运行 origin-mcp doctor，核对预期 Bridge 版本 0.5.1。
下次打开 Origin 之前如果 BRIDGE_UNREACHABLE，或仍有旧 Bridge 实例运行，属于预期。
不要关闭或重启 Origin，不保存、修改正在打开的项目，不手动启动当前窗口的 Bridge。
遇到文件锁定时，报告具体阻塞，不要强制重启。
告知我注册的配置文件。今后使用该配置打开 Origin 窗口将自动启动 Bridge；如果 Origin
当前已经打开，下次打开时生效。
绘图写入前确认目标项目的路径及 PID；显式目标不可用应报错，不得回退到其他窗口。
```

## 工作方式

推荐安装显式传入 `--auto-start`，建议 MCP 和 Windows 内嵌 Bridge 使用同一版本 v0.5.1。
使用已注册 User Files Folder 新打开的 Origin 窗口，启动完成后在 UI 空闲时静默开启
Bridge，保留 Origin.ini 和其他启动事件。安装器核对当前 Windows 用户实际使用的
LocalApplicationData/OriginLab/Apps 目录，不一致的 `--apps-dir` 或
`ORIGIN_MCP_APPS_DIR` 在注册前报错。各窗口使用按 PID 隔离的认证握手；
关闭一个窗口只清理该窗口的握手。浮标仅显示状态，不安装 Gallery 图标或手动开关。
升级会清理旧 origin-mcp Gallery 注册和文件，保留其他 Origin App。
安装记录只允许同一实际目录重复安装；status 仅用于查询，不提供公开暂停功能。

## 从旧版替换升级

先按上方命令将 MCP 替换为 v0.5.1，移除客户端遗留固定握手参数和环境变量而保留其余设置，
再用 `install-bridge --replace --auto-start` 和核实的 User Files Folder 路径替换旧 Bridge。
自启动仅支持按 PID 发现；v0.3.0 及旧 Bridge 不支持该流程。从 v0.4.0 升级时，同样须同步
重装 Windows Bridge 并重新打开 Origin，以启用原生 `write_worksheet` RPC。从 v0.5.0 升级至
v0.5.1 时无新增 Bridge RPC，现有 v0.5.0 Windows Bridge 与 `origin-mcp v0.5.1` 协议兼容，
可按需选择是否同步重装 Bridge。不要使用旧固定握手配置，
也不要删除其他运行实例的握手文件。`origin-mcp doctor` 和服务启动 stderr 会提示
检测到的固定握手配置。

## 完整卸载 v0.5.1

将以下提示词交给之前配置 MCP 客户端的 AI：

```text
请完整卸载本机的 origin-mcp v0.5.1。
核实原安装方式、实际 MCP 客户端配置、Windows Origin 的 User Files Folder（%Y）
和 Apps 目录（%@A）。确认目标配置及是否有其他配置共用 Apps 目录，不要猜测。
使用安装时相同的 Windows/WSL 环境及注册表目录、临时目录设置。
不要关闭 Origin、保存项目、停止无关 Bridge，或删除其他 MCP 服务、App 和配置。

1. 保留 origin-mcp CLI，先运行：
origin-mcp uninstall-bridge --origin-user-files "<已核实的 User Files Folder>"
必要时传入 --apps-dir "<已核实的 Apps 目录>"。只移除本工具的启动注册、启动脚本、
遗留 Gallery 注册及 Bridge 文件；只停止实际 %Y 和 %@A 与目标一致的 Bridge。
核对 JSON 中各步骤和 ok=true。任一步失败都报告已完成及未完成的步骤，保留 CLI
和客户端服务项，解除阻塞后重试相同命令。不强制重启，不删除无关文件。
2. Bridge 清理成功后，从实际 MCP 客户端配置中仅移除 origin-mcp 服务项，保留其他
服务和设置，回读验证；必要时仅重启 MCP 会话。若失败，保留 CLI 并报告部分完成状态。
3. 按原安装方式卸载 MCP 包。若使用 uv tool：
uv tool uninstall origin-mcp
在原环境核对 uv tool list 和可执行文件解析结果，确认 MCP 服务项、Bridge 文件、
启动事件和 Gallery 注册均已清理，逐项报告结果。
下次正常打开 Origin 时，确认目标配置不再启动 Bridge。
```

同一 Windows 用户的 Origin 配置可能共用 Apps 目录。若其他配置的 Bridge 正在使用
同一目录，或存在无法核实作用域的握手记录，卸载会报错，处理后再重试。不会卸载 Origin
或修改项目。若当前窗口仍缓存 Gallery 图标，下次正常打开时核对，不强制关闭 Origin。
INI 或 Gallery 注册文件被锁时不会重放旧快照；启动脚本或无法确认归属的 App 文件
若被保留，则报告卸载未完成，不会静默删除。已确认停止的 Bridge 若握手文件被锁，
解除锁定后重试；只清理记录中未被替换的握手文件。

结构化绘图类型（`line`、`scatter`、`line_symbol`、`column`、`bar`、`area`、`histogram`、`box`
以及支持预分箱数据、参考圆和独立角向/径向刻度样式的 `polar_bar` 玫瑰图）详见
[类型化绘图说明](docs/typed-plotting.md)。

功能变更、兼容性与升级步骤参见 [v0.5.1 Release 说明](docs/release-notes-v0.5.1.md)；
早期说明见 [v0.5.0 Release 说明](docs/release-notes-v0.5.0.md) 与
[v0.4.0 Release 说明](docs/release-notes-v0.4.0.md)。
Origin 官方事件机制：[On Starting or Exiting Origin](https://docs.originlab.com/labtalk/guide/on-starting-origin/)。
