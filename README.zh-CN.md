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


## 可选：随 Origin 启动 Bridge

默认仍然由用户手动启动。若希望自动启动，先在 Origin 的 Script Window 输入
`%Y=` 查找 User Files Folder，保存工程并关闭所有 Origin 实例，然后执行一次：

```powershell
origin-mcp install-bridge --replace --auto-start --origin-user-files "C:\path\to\User Files"
```

安装程序仅在该用户配置的 `Origin.ini` 中注册独立的启动事件脚本，不覆盖已有
`OEvents.ogs` 或其他事件设置。Origin 启动编译完成后，在 UI 空闲时静默启动各实例
的 Bridge；关闭该实例时沿用原有清理逻辑。MCP 客户端仍需配置 `origin-mcp serve`，
多个 Origin 实例连接时仍需选择目标。自动模式下浮标只显示状态，点击 Apps Gallery
图标不会停止正在运行的自动 Bridge，不增加手动断开或重连操作。启动失败写入
`bridge.log`，不会弹出对话框。

路径可以是 Windows 路径或 WSL 对应路径。自动模式始终使用按 PID 隔离的握手文件，
不共用旧版固定握手文件。普通 `--replace` 更新不会改变已有启动事件注册。
若要恢复手动模式，关闭 Origin 后，将上述命令的 `--auto-start` 换成
`--no-auto-start`。仅移除本项目注册的启动事件。

Origin 官方文档：[On Starting or Exiting Origin](https://docs.originlab.com/labtalk/guide/on-starting-origin/)。
