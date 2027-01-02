# origin-mcp

<p align="center">
  <a href="README.md">English</a> · <strong>中文</strong>
</p>

<p align="center">
  <img src="assets/readme-cover.jpg" alt="" width="600">
</p>

从零设计、面向论文发表级的 **Origin / OriginPro (2026/2027) MCP 服务器**与 **Windows 内置自启动桥接（`Origin MCP Bridge`）**，专为 **原生 Windows（Win-to-Win）** 与 **WSL-to-Windows（WSL-to-Win）** 环境下的确定性科研绘图打造。

## 安装或更新

在 MCP 客户端启动服务的环境（Windows 或 WSL）运行以下命令。需安装 Git 和 uv，
安装 `v0.7.0` 发布标签（后续更新可替换为更高发布标签）。验证本地候选版本时，将第一条命令
替换为 `uv tool install --force "<工作区路径>"`。

在目标 Origin 配置中打开 **Script Window**，输入 `%Y=` 并按回车，获取
User Files Folder 路径并填入下方命令。若需核实 Apps 目录，在同一窗口输入
`%@A=` 并按回车。

```sh
uv tool install --force git+https://github.com/crack-time/origin-mcp@v0.7.0
origin-mcp setup --origin-user-files "<已核实的 User Files Folder>"
```

在 MCP 客户端中配置一个 `origin-mcp` stdio 服务，命令指向已安装的
`origin-mcp` 可执行文件，参数为 `serve`。更新时沿用该服务项。从固定握手模式
迁移时，只移除客户端及其启动环境中的旧 `--handshake` 参数和
`ORIGIN_MCP_BRIDGE_HANDSHAKE` 设置，保留其他参数、环境变量和配置。
重新连接 MCP 客户端以加载更新后的可执行文件。

`setup` 安装同一发行版附带的 Bridge，并为已核实的配置注册启动脚本。下次正常打开
Origin 时会自动加载，无需点击 Apps Gallery。若 Origin 已打开，可继续工作，更新
将在下次打开时生效。每个 Windows 用户可绑定一个 User Files Folder。Origin 2026
仍保留在支持列表中；v0.7.0 仅在 Origin 2027 上完成实机验证。依赖自启动打开多个
Origin 窗口时建议顺序启动（实测相隔 11 ms 同时启动曾漏触发首个窗口）。安装中断或文件
被锁时，处理报错后，对同一目录重新执行 setup 命令。

### 检查连接

下次正常打开 Origin 并加载 Bridge 后，使用 MCP 服务的环境变量设置运行
`origin-mcp doctor`，查看选定窗口的 PID、当前项目、
版本和协议。若列出多个窗口，可用 `origin-mcp doctor --target pid:<PID>` 核实目标，
再将同一目标传给 MCP 工具，或用 `origin_status(target="pid:<PID>", select=True)`
设置会话默认目标。按 `pid:<PID>` 或 `port:<PORT>` 选择会固定窗口本身，按项目名或路径选择会同时固定窗口和已核实的项目，直到重新选择或重新打开该项目。若选定窗口暂时无法连接，请重试该窗口或明确选择另一窗口。
若诊断提示必须更新，请按报错指引安装配套组件后再继续。

## 完整卸载 v0.7.0

将以下提示词交给之前配置 MCP 客户端的 AI：

```text
请完整卸载本机的 origin-mcp v0.7.0。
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

普通 XY 图、单变量图、预分箱极坐标柱图、虚拟矩阵热图、色板调整和保字号画布缩放见
[结构化绘图说明](docs/typed-plotting.md)。

统一安装、跨系统安装锁与目标安全变更及升级步骤参见
[v0.7.0 发布说明](docs/release-notes-v0.7.0.md)。早期说明见
[v0.6.0](docs/release-notes-v0.6.0.md)、
[v0.5.1](docs/release-notes-v0.5.1.md)、[v0.5.0](docs/release-notes-v0.5.0.md)
和 [v0.4.0](docs/release-notes-v0.4.0.md)。
Origin 官方事件机制见 [On Starting or Exiting Origin](https://docs.originlab.com/labtalk/guide/on-starting-origin/)。
