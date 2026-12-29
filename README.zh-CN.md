# origin-mcp

<p align="center">
  <a href="README.md">English</a> · <strong>中文</strong>
</p>

从零设计、面向论文发表级的 **Origin / OriginPro (2026/2027) MCP 服务器**与 **Windows 内置单开关桥接应用（`Origin MCP Bridge`）**，专为 **原生 Windows（Win-to-Win）** 与 **WSL-to-Windows（WSL-to-Win）** 环境下的确定性科研绘图打造。

## 首次安装（推荐）

将以下指令复制给能在本机执行命令的 AI 编程助手。也可以[手动安装](#手动安装)。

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

---

## 为什么采用精简的 12 工具净室架构？

让 AI 智能体直接编写原始 LabTalk 脚本，或调用上百个薄封装的一对一接口来驱动 OriginPro，通常会频繁遇到静默的科研绘图故障：

- **跨平台路径与非 ASCII 文件名**：将 WSL POSIX 路径（`/home/<user>/...`）或中文文件名（`E:\数据\示例.csv`）直接传给 `impASC` / `expGraph` 会导致静默失败或路径乱码。
- **静默数据损坏**：`impCSV` 会把表头文本写入第 1 行数据；单列执行 `wdelrows` 会导致 X 列与 Y 列错位；绘图后不进行数据绑定回读校验，可能会静默绘制过期数据集。
- **多图层缩放与标签漂移**：在同一轮脚本往返中同时执行 `pfit2l` 与 `label` 定位，或混用 `-a` 与 `-n` 选项，会导致标签在 Y 轴量程不同的子图间发生漂移。
- **无法区分的界面卡死**：Origin 内部的模态弹窗会无限期阻塞 COM/UI 线程，使等待交互的弹窗从外部看起来像连接假死。
- **破坏性的默认行为**：意外覆盖 `.opju` 项目文件或破坏性地合并图形，会打断论文手稿的迭代修改流程。

`origin-mcp` 以 **12 个强类型 Pydantic v2 MCP 工具**、**15 条预检 LabTalk 静态语法守卫规则**、**强制性的操作后回读校验**以及**零外部依赖的双线程 Windows 桥接器**取代临时的 LabTalk 猜测式脚本，将网络存活检测与 Origin UI 线程执行彻底解耦。

---

## 架构

```text
=====================================================================
  Windows 或 WSL / Linux AI 智能体（Claude / Codex / Antigravity）
  FastMCP stdio 服务器（`origin-mcp`，12 个强类型工具）
  - protocol.py      : v1 4 字节长度前缀 JSON 协议 + 鉴权
  - paths.py         : Win-to-Win 与 WSL<->Win 路径映射 + 暂存
  - labtalk.py       : 单位/颜色转换器 + 15 条语法守卫规则
  - bridge_client.py : TCP 客户端 + 心跳式 UI 阻塞检测
=====================================================================
                                 | TCP 127.0.0.1:47631（通过 SO_EXCLUSIVEADDRUSE 按 PID 回退临时端口）
                                 | + 256 位 Bearer 令牌
                                 | 按 PID 注册表：%TEMP%\origin-mcp\instances\bridge-<pid>.json
                                 v
=====================================================================
  Windows Origin 2026/2027 内置 Python（支持 1+ 个并行实例）
  单开关 Origin 应用："Origin MCP Bridge"（按窗口 PID 隔离）
  - 状态提示       : Origin 归属的浮动 `MCP ON` 状态胶囊
                     （右键查看项目、PID、端口及停止）
  - IO 线程        : 帧编解码、常量时间鉴权、即时响应 `heartbeat`（不受 Origin UI 阻塞）
  - UI 线程消息泵  : Win32 HWND_MESSAGE + 50 ms SetTimer 看门狗 +
                     IsWindowEnabled 模态弹窗守卫 + 串行化 `originpro` 调用
  - 日志捕获       : 内存变量 `%Z`（`type.redirection = 2048`）
=====================================================================
```

### 核心可靠性保障

- **Windows 桥接器零第三方依赖**：`src/origin_mcp/bridge/` 完全基于 Origin 内置 Python 标准库与自带的 `originpro` 模块运行，无需在 Origin 内部执行任何 `pip install`。
- **真正的多项目（多 Origin 实例）安全支持**：多个 Origin 窗口可通过按 PID 隔离的注册表文件（`%TEMP%\origin-mcp\instances\bridge-<pid>.json`）和 `SO_EXCLUSIVEADDRUSE` 端口回退同时运行 `Origin MCP Bridge`；Origin 窗口直接关闭时会自动进行并发安全的过期文件清理，启停切换严格按 PID 隔离，并提供歧义目标安全守卫（`AMBIGUOUS_ORIGIN_TARGET`），防止 AI 智能体误改错误的 `.opju` 项目。全部 12 个工具均接受可选参数 `target`（`project_name`、完整路径、`pid:<N>` 或 `port:<N>`），可通过 `origin_status(target="...", select=True)` 设置会话粘性默认目标（目标 Origin 关闭后绝不静默回退到其他窗口）。
- **单开关 Origin 应用体验**：Origin 应用库（Apps Gallery）中的单个 `Origin MCP Bridge` 图标仅切换当前 Origin 窗口的桥接器启停；开启后显示 Origin 归属的可拖动 `MCP ON` 浮动状态胶囊（右键可查看实时项目名称、PID、端口、活跃连接数，并支持点击 **停止当前窗口 Bridge**），启动过程无 `print()` 输出（不会弹出 Script Window），若默认端口 `47631` 被占用或被 Hyper-V/WinNAT 保留（`WinError 10013`），则自动回退到临时回环端口。
- **即时模态弹窗检测（`ORIGIN_UI_BLOCKED`）**：IO 线程可立即响应 `heartbeat` 心跳，同时 UI 消息泵持续监控 `IsWindowEnabled(main_hwnd)` 与 `GetWindow(main_hwnd, GW_ENABLEDPOPUP)`。一旦 UI RPC 超时，客户端会探测 `heartbeat`，并返回包含弹窗标题与恢复建议的 `ORIGIN_UI_BLOCKED` 错误，而非含糊的超时报错。
- **零漂移多图层标签定位**：`origin_place_labels` 将 `pfit2l margin:=tight` 隔离在独立的桥接往返中执行，随后在下一轮往返中通过两步式 `label -s -n <name> <text>;` 创建标签（避免 `-a`/`-n` 选项冲突），跨不同 Y 轴量程子图统一换算物理偏移 `dy_mm`，并回读每个标签的 `.x`/`.y` 坐标，检测到偏移即抛出 `LABEL_DRIFT_DETECTED`。
- **强制数据绑定回读校验**：`origin_compose_figure` 锁定 `layer.unit = 4`（毫米）与 `layer.fixed = 1`，按精确的 `<BookShortName>_<Col>` 绘图，并回读 `xof(%C)` 与 `%C`（首/中/尾采样点）；若绑定了过期数据集则抛出 `DATA_BINDING_MISMATCH`。
- **原子化跨平台暂存（Win-to-Win 与 WSL-to-Win）**：`origin_import_table`、`origin_render_preview` 与 `origin_export_figure` 会自动识别原生 Windows（`win-to-win`）或 WSL（`wsl-to-win`）模式，将含非 ASCII 字符或超长路径的文件以安全 ASCII 文件名暂存至 `%TEMP%\origin-mcp-staging`，将默认预览图写入 Windows 的 `%TEMP%\origin-mcp-previews`（WSL 下为 `/tmp/origin-mcp-previews`），并在 `finally` 中带 Windows 临时文件锁重试机制完成清理。
- **默认非破坏性操作**：绝不自动保存或覆盖 `.opju` 文件；`origin_merge_graphs` 默认 `keep_sources=True`；`origin_export_figure` 默认仅导出 PNG（`fmt="png"`，仅在显式指定时导出 `fmt="pdf"`）。

---

## 12 个 MCP 工具

| # | 工具 | 用途 |
| --- | --- | --- |
| 1 | `origin_status` | 发现全部在线 Origin 实例（`instances`）、设置会话默认目标（`select=True`）、清除选择、检查 UI 健康状态，或通过 `stop_bridge=True` 优雅停止指定桥接器（在线实例 ≥2 时需显式指定 `target` 或 `target="all"`） |
| 2 | `origin_list_project` | 通过 `doc -e P`/`W` + `pe_path` 以结构化 JSON 列出项目内全部图形与工作簿及其物理毫米（mm）尺寸 |
| 3 | `origin_inspect_graph` | 深度回读图层信息（mm 几何尺寸、`fixed` 状态、坐标轴/刻度）、已绘制数据集（首/中/尾采样点）及标签 |
| 4 | `origin_import_table` | 自动暂存 CSV/TXT/DAT 至 Windows 临时目录 -> `pe_cd` -> `newbook` -> `impASC`（`options.Sparklines:=0`）-> 回读校验 -> 清理临时文件 |
| 5 | `origin_edit_worksheet` | 在保留原始列的前提下派生公式列，设置 Long Name / Units / Comments / 列属性（designation），以及跨全部列的整行删除 |
| 6 | `origin_compose_figure` | 声明式多图层物理尺寸（mm，`layer.fixed=1`）绘图构建器，内置强制数据集回读断言 |
| 7 | `origin_style_layers` | 声明式设置 `pt` 线宽、`#RRGGBB` 颜色、四边封闭外框、朝外刻度、显式浮点刻度长度，以及可选的角落次刻度检查 |
| 8 | `origin_place_labels` | 原子化三阶段防漂移标签定位（独立 `pfit2l` 往返、`dy_mm` 物理尺寸换算、强制回读漂移检查） |
| 9 | `origin_merge_graphs` | 非破坏性 `merge_graph`（默认 `keep_sources=True`、`+char(10)$+` 分隔符、网格排布） |
| 10 | `origin_render_preview` | 激活目标图形，导出 PNG 预览到本地路径（Windows 默认 `%TEMP%\origin-mcp-previews`），返回物理 mm/cm 及 PNG 像素尺寸用于视觉质量检查 |
| 11 | `origin_export_figure` | 按指定 DPI 导出论文发表级 PNG（默认仅导出 PNG，支持显式指定 PDF）并校验输出尺寸 |
| 12 | `origin_run_labtalk` | 底层逃生通道，支持内存 `%Z`（`type.redirection = 2048`）日志捕获、15 条预检静态语法守卫（默认 `allow_unsafe=False`）及 UI 阻塞检测 |

*（全部 12 个工具均接受可选参数 `target`——支持项目文件名/主干名、完整 Windows 或 WSL 路径、`pid:<N>` 或 `port:<N>`；当仅连接了一个 Origin 实例，或已通过 `origin_status(target="...", select=True)` 固定会话默认目标时，可省略该参数。）*

---

## 手动安装

在 MCP 客户端启动服务的环境（Windows 或 WSL）中准备 Git、uv 和 Python 3.11+。

```bash
uv tool install git+https://github.com/crack-time/origin-mcp@v0.2.0
origin-mcp install-bridge --replace
```

升级时先停止正在运行的桥接器，安装目标版本后重新运行 `origin-mcp install-bridge --replace`。该命令会替换现有应用并清理旧版双应用。

**开发 / 可编辑模式安装（双平台通用）：**

```bash
git clone https://github.com/crack-time/origin-mcp.git /path/to/origin-mcp
cd /path/to/origin-mcp
uv sync --dev
```

开发环境中请在 `origin-mcp` 命令前加 `uv run`。

### 配置 MCP 客户端

按客户端格式添加 stdio 服务 `origin-mcp serve`，保留其他设置。以下示例适用于使用 `mcpServers` 的 JSON 配置。

**原生 Windows（`win-to-win`）：**

```json
{
  "mcpServers": {
    "origin": {
      "command": "origin-mcp",
      "args": ["serve"]
    }
  }
}
```

如果你的 Windows MCP 客户端启动时 `PATH` 中不包含 `%USERPROFILE%\.local\bin`，请填写完整可执行文件路径：

```json
{
  "mcpServers": {
    "origin": {
      "command": "C:\\Users\\<user>\\.local\\bin\\origin-mcp.exe",
      "args": ["serve"]
    }
  }
}
```

**WSL-to-Windows（`wsl-to-win`）：**

```json
{
  "mcpServers": {
    "origin": {
      "command": "/home/<user>/.local/bin/origin-mcp",
      "args": ["serve"]
    }
  }
}
```

也可以在任一平台上通过 `uv` 直接调用本地开发仓库：

```json
{
  "mcpServers": {
    "origin": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/origin-mcp", "origin-mcp", "serve"]
    }
  }
}
```

### 按需启用桥接器

如果应用未显示，请刷新 Apps Gallery。若需重启 Origin，请先保存打开的项目，再自行重启。在你选择的 Origin 2026/2027 窗口中点击 **Origin MCP Bridge** 即可启用。出现 **MCP ON** 表示已开启，再次点击应用即可关闭。

---

## 诊断与实时验证

`doctor` 无法确认应用注册。请检查安装结果中 `ok` 是否为 `true`、`app_dir` 下是否有 `Launch.ogs`，以及 `opx_list_path` 指向的 `OPXList.xml` 是否含有 `Label="Origin MCP Bridge"`。没有在线桥接器时，`doctor` 返回退出码 1 和 `BRIDGE_UNREACHABLE`，这本身不表示安装失败。

```bash
# 检查运行模式（win-to-win / wsl-to-win）、路径检测、Apps 目录、按 PID 注册表及全部在线桥接器状态
origin-mcp doctor

# 启用后列出在线桥接器（或通过 --target 检查指定实例）
origin-mcp status
origin-mcp status --target "示例.opju"

# 远程优雅停止指定 Origin 桥接器（或全部已连接实例）
origin-mcp status --stop --target "pid:12345"
origin-mcp status --stop --target all
```

### 环境变量（可选覆盖项）

| 变量名 | 用途 |
| --- | --- |
| `ORIGIN_MCP_BRIDGE_HANDSHAKE` | 将桥接器与客户端均固定到单一显式握手 JSON 文件路径（禁用多实例注册表扫描） |
| `ORIGIN_MCP_BRIDGE_PORT` | 首选 Windows 回环监听端口（默认：`47631`） |
| `ORIGIN_MCP_TEMP_DIR` | 用于暂存文件与默认握手文件的 Windows 临时目录（若 Windows 用户名包含非 ASCII 字符如 `C:\Users\张三` 且未开启 8.3 短路径，可设为例如 `C:\OriginMCPTemp`，可通过 `origin-mcp doctor` 的 `windows_temp_ascii_safe` 项验证） |
| `ORIGIN_MCP_PREVIEW_DIR` | `origin_render_preview` 默认 PNG 预览缓存目录 |
| `ORIGIN_MCP_APPS_DIR` | `install-bridge` 目标 OriginLab `Apps` 目录 |
| `ORIGIN_MCP_WIN_USER` | 覆盖 Windows 用户名（主要用于 WSL 下自动探测 `/mnt/c/Users`） |

---

## 开发与测试

```bash
# 离线单元测试与本地回环模拟桥接测试（默认跳过实时 Origin 端到端测试）
uv run pytest -v

# 严格类型检查
uv run mypy --strict src tests

# 代码检查与格式校验
uv run ruff check src tests
uv run ruff format --check src tests

# Origin 2026/2027 实时端到端测试套件（需启动 Origin 并开启桥接器）
uv run pytest tests/e2e_origin_live.py --run-live-origin
```

---

## 许可证

MIT — 详见 [LICENSE](LICENSE)。
