# origin-mcp

<p align="center">
  <a href="README.md">English</a> · <strong>中文</strong>
</p>

<p align="center">
  <img src="assets/readme-cover.jpg" alt="" width="600">
</p>

从零设计、面向论文发表级的 **Origin / OriginPro (2026/2027) MCP 服务器**与 **Windows 内置单开关桥接应用（`Origin MCP Bridge`）**，专为 **原生 Windows（Win-to-Win）** 与 **WSL-to-Windows（WSL-to-Win）** 环境下的确定性科研绘图打造。

## 首次安装（推荐）

将以下指令复制给能在本机执行命令的 AI 编程助手。

```text
请直接在本机部署 origin-mcp。找出我使用的 MCP 客户端及其启动 stdio 服务的环境（Windows 或 WSL），不确定时先问我。
在该环境中尽可能补装 Git、uv 和 Python 3.11+，确保工具目录在 PATH 中，再执行以下命令。
uv tool install git+https://github.com/crack-time/origin-mcp@v0.3.0
origin-mcp install-bridge --replace
核对安装结果中的 ok、app_dir 下的 Launch.ogs 和 opx_list_path 中的 Origin MCP Bridge 注册项。
按客户端实际格式合并 origin-mcp serve 配置，保留其他设置，回读配置并核实启动路径。
运行 origin-mcp doctor，报告版本、运行模式和路径。启用前出现 BRIDGE_UNREACHABLE 属正常现象。
不要关闭或重启 Origin，也不要开启桥接器，包括测试时。如有需要，提醒我刷新应用库或先保存打开的项目再自行重启 Origin。
由我决定是否在选定窗口的 Apps Gallery 点击 Origin MCP Bridge。
仅在我启用后，才可用 origin-mcp status 只读验证连接。
```


## 未发布候选功能：随 Origin 自动启动 Bridge（可选）

**稳定版 v0.3.0 尚不支持** `--auto-start` 和 `--no-auto-start`，上方稳定版安装
流程不变。测试候选功能时，从候选源码安装 MCP CLI，再用同一版本替换 Windows Bridge
App。正式发布后，MCP 和 Bridge 必须来自同一次发布。

### 候选版推荐安装：交给 AI 一次配置

以下提示词仅供已审查的**未发布候选源码**测试，不能用于 v0.3.0。安装完成后，用户正常打开
Origin 即可启动 Bridge。

```text
为我安装并配置已审查的 origin-mcp 候选版本。识别实际使用的 MCP 客户端及其
stdio 服务运行环境（Windows 或 WSL），从候选源码安装对应 MCP CLI：
uv tool install --force "<候选源码目录>"。
核实目标 Origin User Files Folder（%Y）及 Apps 目录（%@A）；不确定配置文件时
询问我，不要猜测其他用户的目录。
仅检查 origin-mcp 客户端配置，移除旧 --handshake 和 ORIGIN_MCP_BRIDGE_HANDSHAKE
参数/环境变量（含继承值），保留其他设置。配置 origin-mcp serve 并验证可执行路径。
安装同版本 Bridge：origin-mcp install-bridge --replace --auto-start
--origin-user-files "<已核实的 User Files Folder>"。
核对安装结果、启动注册和事件脚本，报告版本、候选提交、目标路径、auto_start=true 和
activation=next_origin_launch。不要关闭或重启当前 Origin，不主动启用当前窗口
的 Bridge，不保存或修改正在打开的项目。若文件被锁定，报告具体阻塞。
自启动作用于之后使用此配置文件打开的 Origin 窗口；如果 Origin 已打开，
告知用户下次打开时生效。绘图写入前确认项目及 PID/target，显式目标不可用就
报错，不得回退到另一个窗口。
```

### 安装与替换升级细节（手动模式为可选方案）

1. 在 MCP 客户端启动服务的环境（Windows 或 WSL）安装对应新版 MCP CLI，保留
   正在打开的 Origin 及其项目。
2. 仅在有意选择手动模式时，全新安装运行 `origin-mcp install-bridge`；已有 App 则运行
   `origin-mcp install-bridge --replace`。普通安装、升级都不新增或开启自动启动。
   已经由用户显式开启的注册在普通升级中保留，按下文撤销即可关闭。
3. 检查实际 MCP 客户端的 origin-mcp 服务配置。保留原可执行文件和其他设置，仅从
   args 去掉 `--handshake <path>`（或 `--handshake=<path>`），从 env 去掉
   `ORIGIN_MCP_BRIDGE_HANDSHAKE`，同时清除 Windows 和 WSL 中继承的旧环境变量。
   重启 MCP 客户端，使用 `origin-mcp serve` 按 PID 自动发现。
   `origin-mcp doctor` 和服务启动 stderr 会提示检测到的固定握手配置。
   不要手动删除另一个实例的握手文件。固定握手仅留作旧 Gallery 手动兼容模式，
   不支持自动启动。
4. 仅手动模式需要用户在选定 Origin 窗口的 Apps Gallery 点击 Bridge；推荐的显式
   自启动模式不需要点击图标。使用
   `origin_status` 确认项目路径和 PID，即使仅发现一个 Bridge 也不应猜测目标项目；
   其他 Origin 窗口可能没有 Bridge。多实例必须指定正确的 `target` 或显式选择。

### 显式启用：对该配置文件的后续窗口生效

在目标 Origin 配置的 Script Window 输入 `%Y=` 查找 User Files Folder，输入
`%@A=` 核对实际 Apps 目录。使用候选版本执行：

```powershell
origin-mcp install-bridge --replace --auto-start --origin-user-files "C:\path\to\User Files"
```

启动注册作用于**之后使用此 User Files Folder 打开的所有 Origin 窗口**。安装器核对
Origin 实际使用的每用户 LocalApplicationData/OriginLab/Apps 目录，不匹配的
`--apps-dir` 或 `ORIGIN_MCP_APPS_DIR` 在注册之前报错。保留其他
Origin.ini/OEvents.ogs 设置。每个窗口静默启动并使用各自的按 PID 认证握手；若 Origin
已打开，启动注册下次打开时生效，不关闭、重启或
主动开启当前窗口；文件被锁定时报告具体阻塞。
关闭一个窗口只清理它自己的握手。自动模式浮标仅显示状态，Gallery 图标不会停止
当前自动 Bridge。

通过 MCP 停止当前 Bridge 时，核对目标后显式调用
`origin_status(target="pid:<pid>", stop_bridge=True)`。同一 Origin 进程不会自动重连；
用户主动点击 Gallery 图标可开启普通手动 Bridge。下一次打开使用已启用配置的 Origin
进程仍会自动启动。

### 撤销授权，无需重新安装

执行独立的配置撤销，无须关闭当前项目：

```powershell
origin-mcp install-bridge --no-auto-start --origin-user-files "C:\path\to\User Files"
```

撤销不依赖 App 刷新和 OPXList.xml。`auto_start: false` 与 `app_refreshed: false`
表示仅撤销注册。若事件脚本被锁定或无法确认归属，`startup_event_retained: true`
表示保留文件但已取消注册，不影响其他启动事件。撤销不会停止当前运行的 Bridge；
如有需要显式指定目标停止。后续窗口恢复手动启动。

版本兼容、破坏性变更和升级步骤参见[候选发布说明](docs/release-notes-next.md)。

Origin 官方机制：[On Starting or Exiting Origin](https://docs.originlab.com/labtalk/guide/on-starting-origin/)。
