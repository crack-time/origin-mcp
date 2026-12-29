# origin-mcp

<p align="center">
  <a href="README.md">English</a> · <strong>中文</strong>
</p>

<p align="center">
  <img src="assets/readme-cover.jpg" alt="origin-mcp 封面，展示折线图、柱状图和环形图" width="600">
</p>

从零设计、面向论文发表级的 **Origin / OriginPro (2026/2027) MCP 服务器**与 **Windows 内置单开关桥接应用（`Origin MCP Bridge`）**，专为 **原生 Windows（Win-to-Win）** 与 **WSL-to-Windows（WSL-to-Win）** 环境下的确定性科研绘图打造。

## 首次安装（推荐）

将以下指令复制给能在本机执行命令的 AI 编程助手。

```text
请直接在本机部署 origin-mcp。找出我使用的 MCP 客户端及其启动 stdio 服务的环境（Windows 或 WSL），不确定时先问我。
在该环境中尽可能补装 Git、uv 和 Python 3.11+，确保工具目录在 PATH 中，再执行以下命令。
uv tool install git+https://github.com/crack-time/origin-mcp@v0.2.0
origin-mcp install-bridge --replace
核对安装结果中的 ok、app_dir 下的 Launch.ogs 和 opx_list_path 中的 Origin MCP Bridge 注册项。
按客户端实际格式合并 origin-mcp serve 配置，保留其他设置，回读配置并核实启动路径。
运行 origin-mcp doctor，报告版本、运行模式和路径。启用前出现 BRIDGE_UNREACHABLE 属正常现象。
不要关闭或重启 Origin，也不要开启桥接器，包括测试时。如有需要，提醒我刷新应用库或先保存打开的项目再自行重启 Origin。
由我决定是否在选定窗口的 Apps Gallery 点击 Origin MCP Bridge。
仅在我启用后，才可用 origin-mcp status 只读验证连接。
```
