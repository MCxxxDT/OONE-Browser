# oone-browser CLI 与 MCP 全量参考手册（v0.11.1）

> 本手册与统一命令注册表（`src/oone_browser/command_registry.py`）保持同步，覆盖全部 **37 个服务级命令（CLI / MCP / Daemon 共享）** 与 **3 个 CLI 专属生命周期/流式命令（`daemon`、`watch`、`mcp`）**。

## 全局选项

- `--profile <name>`：逻辑配置隔离名（默认 `default`），每个 profile 独立拥有状态库、快照缓存、守护进程通信端点与托管浏览器配置目录。
- `--port <int>` / `--cdp-http <url>`：显式指定本地 `127.0.0.1` CDP 调试端点。
- `--data-dir <path>`：覆盖运行态根目录（也支持环境变量 `OONE_BROWSER_DATA_DIR`）。
- `--fast`：跳过物理拟人等待（仅用于离线测试或显式低敏快模式）。
- `--no-daemon`：绕过已运行的本机 profile 守护进程，直接执行。
- `--on-pause <wait|fail>`：遇到用户人工介入暂停时，默认 `wait`（释放锁并零 Token 静默等待交还，不断对话）；传入 `fail` 则立即返回退出码 `13`。
- `--pause-wait-timeout <seconds>`：`--on-pause wait` 最大静默等待时长（默认 `600` 秒）。
- `--dialog-policy <dismiss|accept|manual>`：遇到网页原生 `alert`/`confirm`/`prompt` 弹窗时的处置策略（默认 `dismiss` 毫秒级自动取消并脱敏上报弹窗内容；`manual` 立即报错 `JS_DIALOG_OPEN` 退出码 `13` 绝不卡死）。

## 统一 JSON 输出格式

成功响应：

```json
{
  "ok": true,
  "command": "click",
  "profile": "default",
  "data": { "x": 318.5, "y": 241.2, "ref": "@e3", "button": "left", "click_count": 1, "page_tab_count": 1, "new_tabs_opened": [] },
  "meta": {
    "visibility": "visible_unfocused",
    "ownership": "managed",
    "paced_wait_seconds": 0.42,
    "consecutive_actions": 3,
    "next_recommended_cooldown_seconds": 19.5,
    "elapsed_ms": 640,
    "page_tab_count": 1,
    "window_count": 1,
    "new_tabs_opened": [],
    "resumed_from_pause": false,
    "main_world_fallback": false,
    "dialogs_handled": []
  },
  "error": null
}
```

用户接管后交还恢复响应（`--on-pause wait`）：

```json
{
  "ok": true,
  "command": "click",
  "profile": "default",
  "data": {
    "paused_and_resumed": true,
    "still_paused": false,
    "action_skipped_for_recheck": true,
    "pause_reason": "user_takeover",
    "waited_seconds": 14.2,
    "page_tab_count": 1,
    "window_count": 1,
    "current_page": { "target_id": "...", "url": "https://...", "title": "..." }
  },
  "meta": { "resumed_from_pause": true, "page_tab_count": 1, "window_count": 1, "elapsed_ms": 14320 },
  "error": null
}
```

## 全部 37 个统一服务命令速查（CLI ↔ MCP 1:1 映射）

### 1. 会话与标签页管理（7 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser start [--url <url>] [--attach \| --managed] [--browser-exe <path>] [--wait-timeout 10] [--new-tab] [--allow-url-new-tab] [--overlay \| --no-overlay]` | `browser_start` | 复用当前 profile 或探测已有调试口，必要时拉起独立托管窗口（单实例防多窗） |
| `oone-browser status` | `browser_status` | 纯只读查询连接状态、窗口可见性、脱敏 URL/标题、视口、`page_tab_count`、`window_count` 与节拍 |
| `oone-browser show` | `browser_show` | 显式将浏览器窗口与绑定标签页切到前台（用于请用户人工登录/操作） |
| `oone-browser stop [--force] [--include-external]` | `browser_stop` | 优雅关闭托管浏览器（杀进程前跨平台核验 PID 身份防误杀）或从外部浏览器干净断开 |
| `oone-browser tabs` | `browser_tabs` | 列出全部已打开页面标签（自动脱敏 URL 与标题） |
| `oone-browser tab <target_id>` | `browser_select_tab` | 绑定并激活指定标签页（不抢系统焦点，同步唤醒合成面） |
| `oone-browser navigate <url> [--new-tab] [--allow-url-new-tab] [--wait-seconds 0] [--wait-timeout 8] [--wait-until auto\|complete\|interactive\|domcontentloaded\|snapshot-ready]` | `browser_navigate` | 在当前绑定标签页跳转网址（默认硬拦截非点击式 URL 新开标签；支持分级完成判定与已渲染页 `partial` 可用降级，未提交超时或落入错误页显式报 `ACTION_TIMEOUT`） |

### 2. 页面感知、读取与诊断（4 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser snapshot [--all] [--include-offscreen] [--include-elements] [--max-elements 120] [--since <snapshot_id\|last>]` | `browser_snapshot` | 零 `Runtime.enable` 紧凑 AX 树快照（按真实视觉阅读顺序排列、截断优先保护表单控件）；传 `--since <snapshot_id\|last>` 开启增量模式，保持已有 `@eN` 稳定且仅回传新增/变化/消失控件（换页自动回退全量） |
| `oone-browser read [--region x,y,w,h] [--full-page] [--max-chars 4000]` | `browser_read` | 零 `Runtime.enable` 毫秒级可见文本速读并自动脱敏，免去为读正文/弹窗反复截屏 |
| `oone-browser screenshot [--clip x,y,w,h] [--document-coords] [--full-page] [--format png\|jpeg] [--quality 85] [--scale 1.0] [--out <path>]` | `browser_screenshot` | 按需视口/局部/整页截屏（滚动页 `--clip` 自动对齐当前视口；MCP 默认直出图片内容 + 元数据） |
| `oone-browser logs [--listen-seconds 0] [--url-contains <str>] [--status-min 0] [--limit 50] [--no-resources]` | `browser_logs` | 零 `Runtime.enable` / 零 `Console.enable` 页面诊断：汇总脱敏网络响应/失败请求、隔离世界资源耗时与可见错误告警条 |

### 3. 拟人交互、文件传输与批处理（8 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser click [--ref eN \| --x <x> --y <y>] [--width 0] [--height 0] [--button left\|right\|middle] [--count 1] [--no-jitter] [--force] [--pace auto\|brisk\|stealth\|none]` | `browser_click` | 拟人非对称贝塞尔曲线点击（含轻度过冲回正、非中心偏态落点、页面世代栅栏、禁用拦截 `ELEMENT_DISABLED` 与遮挡检测 `ELEMENT_OCCLUDED`；PowerShell 下写 `e1` 或 `'@e1'`） |
| `oone-browser type (--text <str> \| --text-file <path> \| --stdin) [--ref eN \| --x <x> --y <y>] [--clear] [--newline shift-enter\|enter] [--force] [--pace auto\|brisk\|stealth\|none]` | `browser_type` | 拟人中英混排逐字输入（含标点与中英切换微停顿、长文换气停顿、禁用拦截与零明文回显的长度变更 `verification` 核验） |
| `oone-browser key --key <name> [--modifiers ctrl,shift,alt,meta] [--pace auto\|brisk\|stealth\|none]` | `browser_key` | 发送原生键盘按键或组合快捷键 |
| `oone-browser scroll --dy <px> [--ref eN \| --x <x> --y <y>] [--steps N] [--pace auto\|brisk\|stealth\|none]` | `browser_scroll` | 拟人正弦曲线滚轮滚动（支持指定滚动容器，返回真实观测位移 `actual_delta_y`、`moved` 与 `at_top`/`at_bottom` 边界） |
| `oone-browser batch (--steps <json> \| --steps-file <path> \| --stdin) [--continue-on-error]` | `browser_batch` | 单进程单连接批执行，支持批内语义 `match`、`wait_text`、`assert_text` 与 `read`，遇接管/过期/断言失败立即撤单 |
| `oone-browser wait [--seconds N \| --reading-chars N \| --cooldown] [--dry-run]` | `browser_wait` | 自然阅读停顿、显式等待或节拍冷却 |
| `oone-browser upload --file <path> [--file <path2> ...] [--ref eN] [--selector <css>]` | `browser_upload` | 纯裸 CDP（`DOM.setFileInputFiles`）本地文件上传，支持 `@eN` 定位或 CSS 选择器，全程零 `Runtime.enable` |
| `oone-browser downloads [--action list\|wait\|configure] [--timeout 30]` | `browser_downloads` | 查看隔离下载目录、配置静默下载路径或等待当前下载落盘完成（均在用户数据区内按 profile 隔离） |

> 节拍档位 `--pace` 说明：`auto`（默认，自然感知宏观间隔，连发时温和防突发）、`brisk`（零步间额外停顿但保留动作内拟人微轨迹，适合交互提速）、`stealth`（全套防风控突发限流 + 温和休息 + 拟人驻留）、`none`（跳过全部拟人节拍）。

### 4. 登录态与会话数据迁移（2 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser state export --out <path> [--no-cookies] [--no-storage] [--url <url>]` | `browser_state_export` | 将 Cookie 与 `localStorage`/`sessionStorage` 导出为本机 `0600` 权限 JSON 文件；命令行仅回显条数与域名摘要，**零明文凭证泄露** |
| `oone-browser state import --file <path> [--no-cookies] [--no-storage]` | `browser_state_import` | 从本地 JSON 恢复 Cookie 与 Web Storage，全程零明文回显 |

### 5. 人工接管控制门（4 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser pause [--reason <text>]` | `browser_pause` | 挂起控制门，让人工接管浏览器 |
| `oone-browser resume` | `browser_resume` | 将控制权交回 Agent 并唤醒等待中的命令 |
| `oone-browser abort [--reason <text>]` | `browser_abort` | 彻底终止当前 profile 的 Agent 任务 |
| `oone-browser await-resume [--timeout 600]` | `browser_await_resume` | 零 LLM Token 静默等待用户交回并返回最新页面状态 |

### 6. 原生零 DOM 注入覆盖层（3 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser overlay start [--no-click-takeover]` | `browser_overlay_start` | 启动 Windows / macOS 原生发丝微光边、拟人光标与 38px 灵动岛接管胶囊（空闲默认 60 秒自动隐身，支持 `OONE_BROWSER_OVERLAY_HOLD_SECONDS` 自定义；暂停待交回期间常驻不隐身） |
| `oone-browser overlay status` | `browser_overlay_status` | 查看覆盖层运行状态、平台能力及探活诊断信息（`probe_error`） |
| `oone-browser overlay stop` | `browser_overlay_stop` | 停止原生覆盖层（不关闭浏览器，强杀前校验进程身份） |

### 7. Stage 3 固定流程 0 Token 配方与语义录制（9 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser recipe save (--json <str> \| --file <path> \| --stdin)` | `browser_recipe_save` | 校验并保存带严格网址边界与语义锚点的固定流程配方 |
| `oone-browser recipe list` | `browser_recipe_list` | 列出已保存配方及变量清单 |
| `oone-browser recipe show <name>` | `browser_recipe_show` | 查看指定配方的完整定义 |
| `oone-browser recipe delete <name>` | `browser_recipe_delete` | 删除指定配方 |
| `oone-browser recipe patch <name> --step <idx> [--anchor-json <json>] [--label <str>] [--text-template <str>] [--url-pattern <str>]` | `browser_recipe_patch_step` | 单步自愈修补改版后的配方步骤并自增版本号 |
| `oone-browser recipe run <name> [--var K=V] [--vars-json <json>] [--start-step 0] [--after-takeover handoff\|verify] [--confirm-policy by_risk\|ask_all\|allow_all] [--allow-irreversible] [--skip-gates] [--dry-run]` | `browser_recipe_run` | 0 Token 拟人回放固定流程（支持低/中/高三级风险分级确认，默认 `by_risk` 在高危或不可逆步骤前自动停手，人工接管后默认交回 AI 复核） |
| `oone-browser recipe record-start <name> [--url-pattern <pat>] [--description <text>]` | `browser_recipe_record_start` | 开启语义配方录制（零 `Runtime.enable`，仅捕获录制期间通过 OONE CLI/MCP 发出的语义动作与 AX 锚点，不含浏览器内人手直接点击；输入文本自动参数化为 `{{input_N}}` 绝不落盘明文，自动识别高危步骤） |
| `oone-browser recipe record-status` | `browser_recipe_record_status` | 查看当前正在录制的配方草稿状态与已捕获步数 |
| `oone-browser recipe record-stop [--no-save] [--discard]` | `browser_recipe_record_stop` | 停止录制并校验/落盘生成标准 Stage 3 配方（可仅返回 JSON 草稿或丢弃） |

## CLI 专属命令（不注册为 MCP 工具）

| 命令 | 说明 | 为何仅限 CLI |
| :--- | :--- | :--- |
| `oone-browser daemon start \| status \| stop [--idle-timeout 1800]` | 管理本机轻量常驻守护（macOS/Linux 走 `0600` UDS 且自动处理超长路径，Windows 走回环随机端口 + Bearer 令牌） | 用于加速 CLI 多进程调用；MCP Server 自身已是常驻热连接进程 |
| `oone-browser watch [--modes nav,title,dom_digest] [--url-contains <str>] [--debounce 1.5] [--min-interval 5] [--exec <cmd> \| --exec-json <json>] [--once] [--max-events N]` | 零 LLM 消耗页面变化监听器，支持持续输出 NDJSON 或触发外部回调脚本 | 属于长驻流式监听/事件推送进程，与请求-响应式 MCP 工具调用模型不同 |
| `oone-browser mcp [--transport stdio] [--toolsets all\|core\|files,control,...]` | 启动常驻热连接 stdio MCP Server（默认 `all` 暴露全部 37 个工具；`--toolsets core` 仅暴露 15 个高频核心工具可省约 47% Schema 词元） | 本身即 MCP 服务宿主入口 |

## 错误码与恢复建议

| 退出码 | 错误码 | 含义与推荐恢复动作 |
| :--- | :--- | :--- |
| `2` | `INVALID_ARGS` | 参数、坐标、裁剪区或 `--ref` 编号不合法，修正后重试（如重新 `snapshot`） |
| `10` | `BROWSER_NOT_RUNNING` / `CDP_CONNECTION_FAILED` / `DAEMON_UNAVAILABLE` / `LAUNCH_TIMEOUT` | 浏览器或守护未启动/启动超时/已断连（若报错含 `retry_suppressed: true` 说明请求已发出但未收到回包，先 `status`/`read`/`snapshot` 核实切勿盲目重跑） |
| `10` | `BROWSER_MISSING` | 未找到本机 Chrome/Edge/Brave/Chromium/Arc，传入 `--browser-exe <path>` |
| `10` | `PORT_CONFLICT` | 端口被占用，或同 `profile` 已有存活 Chrome 锁定配置目录（请省略 `--port` 直接复用，或先 `stop`） |
| `11` | `TAB_NOT_FOUND` / `STALE_TARGET` / `ELEMENT_DISABLED` / `ELEMENT_OCCLUDED` / `ASSERTION_FAILED` / `RECIPE_NOT_FOUND` / `RECIPE_STEP_FAILED` | 目标标签关闭、页面世代栅栏过期、控件禁用或被遮挡（确认后可 `--force`）、批内 `assert_text` 断言未满足，或配方步骤锚点失效/歧义 |
| `12` | `ACTION_TIMEOUT` / `SCREENSHOT_FAILED` | 操作或截屏超时；**对有状态提交禁止盲目重试**，先 `status` + `read`/`snapshot` 核实现状 |
| `13` | `NEW_TAB_BLOCKED` / `FORBIDDEN_CDP_METHOD` / `RECIPE_PRECONDITION_MISMATCH` | 拦截非点击 URL 新开标签、物理拦截禁用 CDP 域，或当前页面不满足配方前置网址/必选锚点（零点击退回常规 AI 流程） |
| `13` | `JS_DIALOG_OPEN` | 在 `--dialog-policy manual` 下检测到未处理的浏览器原生弹窗（`alert`/`confirm`/`prompt`），可切回 `dismiss`/`accept` 或交由人工处理 |
| `13` | `EXECUTION_PAUSED` / `EXECUTION_ABORTED` | 人工已暂停或中止执行；`paused` 时可执行 `await-resume` 等待交还，`aborted` 时彻底停止 |
| `14` | `LOCK_TIMEOUT` | 同 profile 正有其他命令执行中（默认 60s 超时），等待片刻后再试 |
| `20` | `MCP_DEPENDENCY_MISSING` / `MCP_DEPENDENCY_INCOMPATIBLE` / `WATCH_CALLBACK_FAILED` / `INTERNAL_ERROR` | 未安装 `[mcp]` 扩展或版本不兼容（请运行 `uv tool install "oone-browser[mcp] @ ..."` 或 `uv sync --extra mcp`）、`watch` 回调执行失败/超时，或未分类内部错误 |

## Stage 3 `recipe save` JSON 结构规范

仅用于**用户明确确认的高频固定流程**（不固定/探索性任务严禁使用）：

```json
{
  "name": "daily_export",
  "description": "固定报表导出流程",
  "start_url_pattern": "https://portal.example.com/reports/*",
  "precondition_anchors": [
    {"role": "button", "name_contains": "导出"}
  ],
  "steps": [
    {
      "op": "type",
      "label": "填写日期",
      "anchor": {"role": "textbox", "name": "日期"},
      "text_template": "{{date}}",
      "clear_first": true
    },
    {
      "op": "click",
      "label": "点击导出按钮",
      "anchor": {"role": "button", "name_contains": "导出"},
      "wait_for_anchor_seconds": 3.0,
      "irreversible": true
    }
  ]
}
```

- 支持的 `op`：`click`、`type`、`key`、`scroll`、`wait`、`assert_anchor`、`assert_url`。
- 语义锚点 `anchor` 支持字段：`role`（如 `button`/`link`/`textbox`/`clickable`/`card`）、`name`（精确匹配）、`name_contains`（包含匹配，推荐用于带动态数字的按钮）、`nth`（多匹配时的 0 基索引）、`allow_disabled`（默认 `false`）。
- 若目标按钮掉出当前视口，回放引擎会自动平滑滚动将其带入视野再点击；异步弹窗默认最多短等待 `wait_for_anchor_seconds: 3.0` 秒。
