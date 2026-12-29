# OONE Browser

中文 | [English](README.en.md)

[![CI](https://github.com/MCxxxDT/OONE-Browser/actions/workflows/ci.yml/badge.svg)](https://github.com/MCxxxDT/OONE-Browser/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%2B-blue)
![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)
![License](https://img.shields.io/badge/license-AGPL--3.0%20%2F%20Commercial-blue)

面向多模态 Coding Agent（Antigravity、Claude Code、Codex 等）的**跨平台（Windows / macOS / Linux）通用原生 CDP 浏览器拟人交互工具（CLI / MCP）与配套 Skill**。

## 核心定位

- **100% 通用、技术中立**：不绑定任何业务站点、不含任何专属选择器或业务 DOM 解析；提供零 `Runtime.enable` 的紧凑无障碍语义快照（`@eN`）与按需视觉截屏，让上层 Agent 兼具高准确度与低 Token 消耗。
- **独立自包含 & 跨平台原生适配**：零外部本地仓路径依赖，所有底层核心（零 `Runtime.enable` + `Page.createIsolatedWorld` 隔离世界裸 CDP 传输、Windows / macOS / Linux 原生窗口与进程查活、拟人键鼠、自然节拍、凭证与 URL 脱敏）均独立内化在 `src/oone_browser/` 内，开箱即用。
- **防风控加固 & 防多窗口护栏**：
  - 始终驱动原版 Chrome / Edge / Brave / Arc，不传 `--enable-automation` 亦不触发新版 Chrome 的不支持命令行警告条（原生 `navigator.webdriver === false`），同时屏蔽崩溃恢复气泡；
  - Profile 级单实例防重拉机制：启动前先按 `--user-data-dir` 跨平台扫描活进程，避免同目录重复开窗或触发 `ProcessSingleton` 静默新开标签；
  - 默认硬拦截“非点击式 URL 新开标签页”（`NEW_TAB_BLOCKED`），防止无来源页瞬移触发强风控检测；
  - 长文本自然换气停顿、连续 10 步温和防过度高频休息，以及重复 `--no-jitter` 同点告警。
- **省 Token、提速、高准度三合一**：
  - `snapshot`：纯 CDP `Accessibility.getFullAXTree` + `DOM.getBoxModel` 与隔离世界视觉补扫混合输出超紧凑 `@eN` 控件列表与精准包围盒，支持 **`--since <snapshot_id|last>` 增量快照**（跨区稳定防 `@eN` 漂移、感知可见正文变化、自动回退扫描选项变化）、透明防泄密水印穿透与真实弹窗遮罩 `[OVERLAY]` 提示、自定义 WebFont PUA 加密数字精确裁剪框（`pua_spans`），附带按标签分槽隔离缓存与视口边缘点击自动夹紧；
  - `read`：零 `Runtime.enable` 毫秒级可见文本速读（支持 `--region x,y,w,h` 或 `[x,y,w,h]` 数组与 `--full-page`，穿透同源 `iframe`/open Shadow DOM、自动剔除隐藏 DOM 与水平隐藏轮播并回报 `pua_spans` 与 `loading` 状态），彻底替代为读正文/弹窗/对话内容而反复截屏看图；
  - `batch`：单进程单连接连续执行多步操作，原生支持**语义 `match` 匹配点击、`hover` 悬停展开菜单、`follow_new_tab` 自动切入新开标签、条件等待 `wait_text`、确定性防错断言 `assert_text` 与批内 `read` 速读**，一轮完成“点→等→核对→输入→确认”闭环，中途遇接管、页面过期或断言失败统一返回顶层 `ok: false` 并立即撤单清空剩余队列；
  - `watch`：7×24 零 LLM 消耗后台变化监听，支持 `--tab`/`--url-pattern` 多标签锁定并发值守、`--region`/`--selector`/`--title-regex` 局部防误报、WebSocket 帧内存过滤（绝不回显原文）、脱敏变化摘要（`--include-region-diff`）、`--overflow coalesce|queue` 队列策略及 `--keep-alive`/`--auto-reconnect`/`--on-health-exec` 健康告警；
  - `daemon`：跨平台轻量常驻守护（macOS/Linux 走 UDS，Windows 走本机回环 Bearer 密钥），支持浏览器热连接复用与断连自愈，并采用 Windows 零子进程原生端口探测，显著降低步间延迟并消除控制台闪现；
  - `recipe`：高频固定流程 0 Token 语义配方回放（严格显式调用 + 前置网址/锚点门禁防误用于非固定任务 + 改版自动停手附带最新快照交回 AI 自愈 + 人工接管交回默认转交 AI 复核绝不盲跑旧计划）。
- **原生零 DOM 注入覆盖层、防自看隐身、一碰即停、前台双击 `Esc` 急停与零 Token 无缝等待**：
  - Windows（Win32 + GDI+ PARGB 双层分层透明窗，精准 `0px` 贴合浏览器真实视口）与 macOS（原生 AppKit / CoreGraphics 伴生窗）在操作系统窗口层贴合渲染微光边、随拟人轨迹移动的 Agent 光标与状态标签，以及顶部居中内凹控制胶囊（官方 OONE 标识 + `接管 / 交回 Agent / 终止任务`），**绝不向网页注入任何脚本或 DOM 节点**，默认对系统截屏可见方便复盘（可按需设 `OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE=1` 排除出系统采集流），Z 轴仅紧贴目标浏览器正上方绝不压盖其他软件（Linux 端当前自动优雅降级，不渲染原生 OS 覆盖层与点击接管，核心 CDP/CLI/MCP/守护功能完整可用）；
  - 物理鼠标点击浏览器页面（一碰即停）、前台受控窗口内 0.8 秒双击 `Esc` 急停或点击底部「接管」按钮，Agent 立刻平滑停手、释放并发锁并进入**零 Token 静默挂起等待（不断对话）**；用户处理完点「交回 Agent」即刻唤醒原对话先复核最新页面再续跑。
- **程序目录 100% 只读**：所有运行态状态库（SQLite WAL）、截图与独立浏览器配置目录统一落盘至系统用户数据区（Windows 为 `%LOCALAPPDATA%\oone-browser\`，macOS 为 `~/Library/Application Support/oone-browser/`，Linux 为 `~/.local/share/oone-browser/`，均可通过 `--data-dir` 或 `OONE_BROWSER_DATA_DIR` 覆盖）。

## 快速开始

### 一条命令安装（推荐）

需要 Python 3.12+ 与 [uv](https://docs.astral.sh/uv/)（或 `pipx`）：

```bash
# CLI 一条命令安装
uv tool install git+https://github.com/MCxxxDT/OONE-Browser.git

# 如需同时启用 MCP Server：
uv tool install "oone-browser[mcp] @ git+https://github.com/MCxxxDT/OONE-Browser.git"

# 或使用 pipx：
pipx install git+https://github.com/MCxxxDT/OONE-Browser.git
```

### MCP 客户端接入（Claude Code / Codex / Cursor）

全局安装 `oone-browser[mcp]` 后，将以下配置粘贴到 MCP 客户端配置即可（推荐使用 `--toolsets core` 仅暴露高频核心工具，相比全量 39 工具显著节省 Schema 词元；需要配方/文件/状态等全部工具时省略 `--toolsets` 或设为 `core,files,control,recipes`）：

```json
{
  "mcpServers": {
    "oone-browser": {
      "command": "oone-browser",
      "args": ["mcp", "--transport", "stdio", "--toolsets", "core"]
    }
  }
}
```

### 接管你日常正在用的浏览器（`--attach`，推荐）

1. **Chrome 136+ 一键开启（最省事）**：在日常 Chrome 地址栏打开 `chrome://inspect/#remote-debugging`，勾选 **Allow remote debugging for this browser instance**，随后运行 `oone-browser start --attach` 并在 Chrome 弹出的授权提示中点击「允许」。
2. **传统启动参数方式**：为 Chrome / Edge / Brave 添加 `--remote-debugging-port=9222` 启动参数，再运行 `oone-browser start --attach --port 9222`。

> **风控最佳实践**：操作自有账号时，**优先 `--attach` 接管你日常使用的原厂浏览器配置**（真实历史/Cookie/扩展环境最自然）；独立的 `--managed` 模式仅建议用于临时隔离任务。注意本机远程调试口（`127.0.0.1`）任务结束后应及时关闭，避免长期暴露本地调试端口。

### 从源码开发运行

```powershell
# 安装依赖与开发工具
uv sync --group dev

# 可选：启用并运行 MCP Server（注意使用 `uv run --extra mcp` 避免 uv 重新同步移除 extra）
uv sync --extra mcp --group dev
uv run --extra mcp oone-browser mcp --toolsets core

# 0. 可选：启动本机轻量常驻守护（多步任务提速、减少终端闪现）
uv run oone-browser daemon start

# 1. 启动或接管本机浏览器（默认单实例防多窗；先复用→探测已有调试端口→拉起独立窗口）
uv run oone-browser start --url "https://example.com"

# 2. 纯只读查看状态（含可见性、脱敏 URL、视口尺寸、page_tab_count 与 window_count）
uv run oone-browser status

# 3. 零 Runtime.enable 紧凑语义快照 + 编号拟人点击（默认去重极省 Token；PowerShell 下写 e1 或 '@e1'）
uv run oone-browser snapshot
uv run oone-browser click --ref e1

# 4. 单进程多步批执行（支持同批内串联 snapshot -> click/type/scroll）
'[{"op":"snapshot"},{"op":"scroll","dy":320},{"op":"status"}]' | uv run oone-browser batch --stdin

# 5. 按需截屏（支持 --clip 局部裁剪省 Token，或 --full-page 整页截图）
uv run oone-browser screenshot --clip 100,120,640,400 --format jpeg --quality 85

# 6. 需要用户登录/确认时显式切到前台并零 Token 等待恢复（不断对话）
uv run oone-browser show
uv run oone-browser pause --reason "user_login"
uv run oone-browser await-resume
# 用户完成后执行：
uv run oone-browser resume

# 7. 零 LLM 消耗通用页面变化监听（支持输出 NDJSON 或触发外部命令）
uv run oone-browser watch --modes nav,title,dom_digest --debounce 1.5 --min-interval 5

# 8. 优雅关闭托管实例与守护（外部接管实例默认仅断开，不关用户浏览器）
uv run oone-browser stop
uv run oone-browser daemon stop
```

## 跨平台能力矩阵

| 能力 | Windows 10/11 | macOS 13+ | Linux (X11 / Wayland / Headless) |
| :--- | :--- | :--- | :--- |
| 核心裸 CDP（零 `Runtime.enable` / 隔离世界 / `snapshot --since` / `read` / `batch` / `recipe` / `watch` / `logs` / `upload` / `downloads` / `state`） | 完整支持 | 完整支持 | 完整支持 |
| 轻量常驻守护（`daemon`）与热连接 MCP | 本机回环随机端口 + Bearer 令牌 | `0600` Unix 域套接字（UDS） | `0600` Unix 域套接字（UDS） |
| 零 DOM 注入原生覆盖层（发光边 / 光标 / 接管胶囊 / 一碰即停 / 双击 `Esc`） | 完整支持（Win32 + GDI+，`WDA_EXCLUDEFROMCAPTURE`） | 完整支持（AppKit / CoreGraphics，首次需 Xcode CLT `swiftc`；点击自动接管与双击 `Esc` 需在「隐私与安全性」授予辅助功能/输入监控权限） | **优雅降级**（不渲染 OS 覆盖层；核心 CLI/MCP/守护与 `pause`/`await-resume`/`resume` 完整可用） |
| 零端口 `--remote-debugging-pipe` 传输 | 不适用 | Python API（`oone_browser.core.cdp_pipe`） | Python API（`oone_browser.core.cdp_pipe`） |

## 常用启动模式

- `oone-browser start`：自动模式（复用当前 profile → 探测 `9222` 等常见调试口 → 自动拉起独立托管窗口）。
- `oone-browser start --attach` / `--port 9222`：显式接管已有调试端口。
- `oone-browser start --managed`：强制拉起独立的常规窗口托管实例（不探测外部端口）。

> **三档风控等级**：`--attach` 日常原厂浏览器（最佳，保留真实历史/Cookie/扩展）> `--managed` 有头原厂窗口 / POSIX 零端口 `--remote-debugging-pipe`（Python API `oone_browser.core.cdp_pipe`，隔离任务适用，`start` 会输出 `fingerprint_risk_hint`）> `--headless`（仅限自动化 CI 与无账号 E2E，切勿用于自有账号）。

## 配套 Skill 挂载（`skills/oone-browser/` & `skills/human-browser-input/`）

本项目提供两套通用 Skill：① 完整控制手册 `skills/oone-browser/`；② 通道无关的独立拟人输入规范 [`skills/human-browser-input/`](skills/human-browser-input/SKILL.md)（可被任何浏览器控制工具复用）。可在项目根目录直接通过符号链接/目录 Junction 挂载到你的 Coding Agent（无需复制副本）：

**Windows (PowerShell)**：

```powershell
$src = (Resolve-Path ".\skills\oone-browser").Path
$roots = @(
  "$env:USERPROFILE\.agents\skills",
  "$env:USERPROFILE\.claude\skills"
)
foreach ($root in $roots) {
  if (Test-Path -LiteralPath $root) {
    $link = Join-Path $root "oone-browser"
    if (-not (Test-Path -LiteralPath $link)) {
      New-Item -ItemType Junction -Path $link -Target $src | Out-Null
    }
  }
}
```

**macOS / Linux (Bash / Zsh)**：

```bash
SRC="$(pwd)/skills/oone-browser"
for root in "$HOME/.agents/skills" "$HOME/.claude/skills"; do
  if [ -d "$root" ] && [ ! -e "$root/oone-browser" ]; then
    ln -s "$SRC" "$root/oone-browser"
  fi
done
```

## 运行测试（离线单测 & 可选真实 Chrome E2E）

```bash
# 默认 100% 离线单元测试（无需联网、不启动真实浏览器）
uv run --extra mcp pytest -q -s

# 可选：在本机已安装 Chrome/Chromium 时运行真实无头 E2E 冒烟套件
OONE_RUN_E2E=1 uv run --extra mcp pytest -q -s tests/e2e/
```

默认测试均基于本地内存模拟 CDP 通道、`FakeClock` 与临时目录运行，不访问外网、不启动真实浏览器、不写入系统真实用户数据目录；真实无头 Chrome E2E 默认跳过，仅在显式设置 `OONE_RUN_E2E=1` 或 `--run-e2e` 时运行。

## 演进路线图、安全模型、防风控文档与公开评测

- **安全模型与保证边界**（`recipe` 门禁 / `state import` 外部浏览器拦截 / 覆盖层与人工接管 / 脱敏范围 / 本地 CDP 与守护假设）：[docs/SECURITY_MODEL.md](docs/SECURITY_MODEL.md)（漏洞私密上报见 [SECURITY.md](SECURITY.md)）
- 演进路线图与协作规范：[docs/ROADMAP.md](docs/ROADMAP.md)
- CDP 协议暴露面与行为防风控说明：[docs/CDP_EXPOSURE_AND_STEALTH.md](docs/CDP_EXPOSURE_AND_STEALTH.md)
- 可复现五指标公开跑分报告：[benchmarks/RESULTS.md](benchmarks/RESULTS.md)（脚本见 [benchmarks/run_benchmark.py](benchmarks/run_benchmark.py)）

## 版权、开源许可与商标保护

Copyright (c) 2026 MCxxxDT & OONE Contributors.

- **双许可模式（AGPL-3.0 + 商业授权）**：本项目采用 **[GNU AGPL-3.0](LICENSE)** 开源协议，同时提供**商业授权（Commercial License）**。个人自用、个人商用及遵守 AGPL-3.0 开源义务的社区项目均可免费使用；如需闭源集成、商业打包售卖或闭源收费 SaaS/API 托管（免除 AGPL-3.0 传染开源义务），请联系版权方获取书面商业授权。
- **OONE 商标保护（AGPL-3.0 第 7(e) 条）**：`OONE` 与 `OONE Browser` 商标权由版权方严格保留，开源代码许可**不授予任何商标使用权**；任何修改版或衍生分发版本必须更换名称、不得冒用官方品牌。完整条款见 [TRADEMARK.md](TRADEMARK.md) 与 [NOTICE](NOTICE)。
