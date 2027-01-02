# oone-browser CLI 与 MCP 全量参考手册（v0.14.0）

> 本手册与统一命令注册表（`src/oone_browser/command_registry.py`、`src/oone_browser/command_registry_extra.py`）保持同步，覆盖全部 **47 个服务级命令（CLI / MCP / Daemon 共享）** 与 **4 个 CLI 专属生命周期/流式/脚本命令（`run`、`daemon`、`watch`、`mcp`）**。

## 全局选项

- `--profile <name>`：逻辑配置隔离名（默认 `default`），每个 profile 独立拥有状态库、按标签分槽的快照缓存、守护进程通信端点与托管浏览器配置目录。
- `--space <name>`：在同一浏览器实例内按独立窗口隔离的 TaskSpace 名称（如 `boss`、`pdd`），自动隔离窗口标签、暂停门禁与按窗口句柄吸附的蓝框覆盖层。
- `--port <int>` / `--cdp-http <url>`：显式指定本地 `127.0.0.1` CDP 调试端点。
- `--data-dir <path>`：覆盖运行态根目录（也支持环境变量 `OONE_BROWSER_DATA_DIR`）。
- `--fast`：跳过物理拟人等待（仅用于离线测试或显式低敏快模式）。
- `--no-daemon`：绕过本机 profile 守护进程直接执行（默认 `start` 及活跃会话命令会自动拉起轻量热守护加速并在 `stop` 后自动退出；设环境变量 `OONE_BROWSER_NO_AUTO_DAEMON=1` 可全局关闭自动守护）。
- `-c` / `--compact`（或环境变量 `OONE_BROWSER_COMPACT=1`）：面向 Coding Agent 的超精简无转义文本输出（可砍掉约 70%–80% 命令行回包词元，同时完整保留人工接管恢复、弹窗处理、新标签、加密字体框与错误码）；传入 `--no-compact` 可强制切回标准 JSON 信封。
- `--on-pause <wait|fail>`：遇到用户人工介入暂停时，默认 `wait`（释放锁并零 Token 静默等待交还，不断对话）；传入 `fail` 则立即返回退出码 `13`。
- `--pause-wait-timeout <seconds>`：`--on-pause wait` 单轮静默等待分段时长（默认 `45` 秒，避免被 60–120s 宿主超时掐断；支持通过环境变量 `OONE_BROWSER_PAUSE_WAIT_TIMEOUT` 覆盖，长超时客户端可设 `600` 秒零轮次静默硬等；到期仍在暂停时返回 `[STILL_PAUSED]` 强指令续等）。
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

## 全部 47 个统一服务命令速查（CLI ↔ MCP 1:1 映射）

> 所有标签级命令均支持 `--tab <target_id>`（MCP 参数 `target_id`）定向操作指定后台标签，不会切换当前活动标签，且每个标签拥有独立的快照缓存槽位。

### 1. 会话与标签页管理（10 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser start [--url <url> \| --resume] [--attach \| --managed] [--browser-exe <path>] [--wait-timeout 10] [--new-tab] [--allow-url-new-tab] [--overlay \| --no-overlay]` | `browser_start` | 复用当前 profile 或探测已有调试口，必要时拉起独立托管窗口（单实例防多窗；`--resume` 可按需重开该档案上次停留的脱敏 URL） |
| `oone-browser status [--tab <target_id>]` | `browser_status` | 纯只读查询连接状态、窗口可见性、脱敏 URL/标题、视口、`page_tab_count`、`window_count` 与节拍；停机时上报持久化登录态与 `last_url` |
| `oone-browser show` | `browser_show` | 显式将浏览器窗口与绑定标签页切到前台（用于请用户人工登录/操作） |
| `oone-browser stop [--force] [--include-external]` | `browser_stop` | 优雅关闭托管浏览器（停机前记录 `last_url`，杀进程前跨平台核验 PID 身份防误杀）或从外部浏览器干净断开 |
| `oone-browser tabs` | `browser_tabs` | 列出全部已打开页面标签（自动脱敏 URL 与标题） |
| `oone-browser tab <target_id>` | `browser_select_tab` | 绑定指定标签页（窗口最小化时不抢前台焦点，返回 `activation_skipped_minimized`） |
| `oone-browser tab close <target_id>` | `browser_close_tab` | 关闭指定页面标签，并在关闭当前绑定标签时自动重绑剩余存活标签 |
| `oone-browser navigate <url> [--tab <target_id>] [--new-tab] [--allow-url-new-tab] [--wait-seconds 0] [--wait-timeout 8] [--wait-until auto\|complete\|interactive\|domcontentloaded\|snapshot-ready]` | `browser_navigate` | 在绑定或指定标签页跳转网址（默认硬拦截非点击式 URL 新开标签；支持分级完成判定与已渲染页 `partial` 可用降级，并自动失效旧快照） |
| `oone-browser back [--steps 1] [--tab <target_id>] [--wait-timeout 8] [--wait-until auto\|...]` | `browser_back` | 零 `Runtime.enable` 浏览器历史后退（基于 CDP `Page.navigateToHistoryEntry`），自动失效旧快照并保留页面历史栈 |
| `oone-browser forward [--steps 1] [--tab <target_id>] [--wait-timeout 8] [--wait-until auto\|...]` | `browser_forward` | 零 `Runtime.enable` 浏览器历史前进（基于 CDP `Page.navigateToHistoryEntry`），自动失效旧快照 |

### 2. 页面感知、读取与诊断（4 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser snapshot [--tab <target_id>] [--all] [--include-offscreen] [--include-elements] [--max-elements 120] [--since <snapshot_id\|last>] [--region x,y,w,h] [--selector <css\|@eN>] [--ref @eN]` | `browser_snapshot` | 零 `Runtime.enable` 紧凑 AX+DOM 混合快照（内置 CSS 隐藏/遮罩过滤、九宫格高 z-index 浮层探测、同源 iframe/Shadow DOM 穿透、`pua_spans` 精准框与 `[OVERLAY]` 提示）；`--region`/`--selector`/`--ref` 支持局部定向扫描省词元；`--since` 保持 `@eN` 稳定并感知正文变化；过期或已移除的 `@eN` 统一返回 `STALE_TARGET`（`details.reason=stale_ref\|dom_detached`）与未知 ref 区分 |
| `oone-browser read [--tab <target_id>] [--region x,y,w,h] [--full-page] [--max-chars 4000] [--decode-pua]` | `browser_read` | 零 `Runtime.enable` 毫秒级可见文本速读（自动过滤隐藏 DOM/隐藏水平轮播、穿透同源 iframe/open Shadow DOM、返回 `ready_state`/`loading`、`overlay_backdrop_detected` 及加密字体 `pua_spans[*].bbox`；加 `--decode-pua` 启用零视觉 Token 本地解码并原地回填明文） |
| `oone-browser decode [--clip x,y,w,h \| --ref eN \| --selector <css> \| --file <path>] [--digits] [--document-coords] [--scale 2.0] [--tab <target_id>]` | `browser_decode` | 零视觉 Token 两层零依赖本地离线解码（纯 stdlib 7 段/几何像素数字解码 + Windows WinRT / macOS Vision 原生 OCR），适用于 PUA 字体、CSS 诱饵、Canvas 与 SVG 加密数字，低置信度（含 Linux 常规字体）诚实返回 `needs_vision: true` 与微裁坐标交多模态读图 |
| `oone-browser screenshot [--tab <target_id>] [--clip x,y,w,h] [--document-coords] [--full-page] [--format png\|jpeg] [--quality 85] [--scale 1.0] [--out <path>]` | `browser_screenshot` | 按需视口/局部/整页截屏（默认按 1:1 CSS 逻辑视口像素输出，免 1.5x/2x 高分屏坐标换算；并在输出中附带 `css_width`/`css_height`/`coord_scale`；`clip` 兼容字符串与 `[x,y,w,h]` 数组，滚动页自动对齐当前视口；MCP 支持 `out_path` 落盘并默认直出图片内容 + 元数据） |
| `oone-browser logs [--tab <target_id>] [--listen-seconds 0] [--url-contains <str>] [--exclude-url <csv>] [--initiator <csv>] [--status-min 0] [--limit 50] [--no-resources]` | `browser_logs` | 零 `Runtime.enable` / 零 `Console.enable` 页面诊断：支持 `--initiator fetch,xhr`（自动兼容 `xmlhttprequest`）、`--exclude-url` 过滤埋点、上报 `spa_route_changed` 与可见错误告警条，自动脱敏凭据与通用身份查询参数 |

### 3. 拟人交互、文件传输与批处理（10 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser click [--tab <target_id>] [--ref eN \| --x <x> --y <y>] [--width 0] [--height 0] [--button left\|right\|middle] [--count 1] [--hold-ms 0] [--no-jitter] [--force] [--pace auto\|brisk\|stealth\|none] [--with-diff]` | `browser_click` | 拟人右偏 Sigma-Lognormal 曲线点击或长按（支持 `--hold-ms 0..15000` 微漂移、原生 `force=0.5`/`buttons` 位掩码、禁用/遮挡拦截；加 `--with-diff` 顺带返回 `[PAGE DELTA]` 并刷新缓存 `@eN`） |
| `oone-browser drag [--tab <target_id>] [--ref/--from-ref eN \| --x/--from-x <x> --y/--from-y <y>] (--to-ref eM [--to-pos center\|left\|right\|top\|bottom] \| --to-x <x> --to-y <y> \| --dx <px> [--dy <px>]) [--steps N] [--duration-ms ms] [--hold-before-ms ms] [--settle-ms ms] [--mode auto\|mouse\|html5] [--cancel-on-fail] [--button left\|right\|middle] [--no-jitter] [--no-overshoot] [--force] [--pace auto\|brisk\|stealth\|none] [--with-diff]` | `browser_drag` | 拟人滑块拖拽与列表排序拖放（支持 `--to-pos` 元素边缘插入落点、`--hold-before-ms`/`--settle-ms` 节奏控制、`--mode auto\|html5` 原生 CDP HTML5 拖拽事件接管防残留幽灵、自动清理误选正文、`--cancel-on-fail` 失败发 ESC 收尾及 DOM 变化探针告警，兼容 `--with-diff`） |
| `oone-browser hover [--tab <target_id>] [--ref eN \| --x <x> --y <y>] [--width 0] [--height 0] [--dwell-ms 0] [--pace auto\|brisk\|stealth\|none]` | `browser_hover` | 拟人贝塞尔轨迹移入目标并悬停，用于触发展开 `:hover` 下拉菜单、悬浮卡片或工具提示（不产生点击） |
| `oone-browser type (--text <str> \| --text-file <path> \| --stdin) [--tab <target_id>] [--ref eN \| --x <x> --y <y>] [--clear] [--newline shift-enter\|enter] [--force] [--pace auto\|brisk\|stealth\|none] [--with-diff]` | `browser_type` | 拟人中英混排逐字输入（支持 `contenteditable` 富文本区、禁用拦截、零明文长度变更 `verification` 核验与长度不一致自动告警 `[WARN: content_length_mismatch]`、以及可选 `--with-diff` 增量回传；`--pace none` 跳过全部步间与动作内拟人停顿） |
| `oone-browser key --key <name> [--tab <target_id>] [--modifiers ctrl,shift,alt,meta] [--pace auto\|brisk\|stealth\|none] [--with-diff]` | `browser_key` | 发送原生键盘按键或组合快捷键（支持 `--with-diff` 增量回传） |
| `oone-browser scroll --dy <px> [--tab <target_id>] [--ref eN \| --x <x> --y <y>] [--steps N] [--pace auto\|brisk\|stealth\|none] [--with-diff]` | `browser_scroll` | 拟人正弦曲线滚轮滚动（未指定 `--ref/--x/--y` 时跟随当前指针所在可滚动容器；滚完自动短暂等待落稳，支持 `--with-diff` 增量回传） |
| `oone-browser batch (--steps <json> \| --steps-file <path> \| --stdin) [--tab <target_id>] [--continue-on-error] [--with-diff]` | `browser_batch` | 单进程单连接批执行，支持 `click`（含 `hold_ms`）/`drag`/`hover`/`type`/`key`/`scroll`/`scroll_to_text`（合法字段：`contains`、`ref`/`x`/`y`、`dy`/`delta_y`、`max_scrolls`、`click_matched`、`optional`、`pace`）/`upload`/`wait`/`wait_text`/`assert_text`/`read`/`snapshot`（支持 `region`/`selector`）/`screenshot`/`status`、单步 `dialog_policy`、语义 `match`、`follow_new_tab: true`、`--with-diff` 批后增量回传；子步失败中止时外层统一返回 `ok: false` |
| `oone-browser wait [--seconds N \| --reading-chars N \| --cooldown \| --reset-pacing] [--dry-run]` | `browser_wait` | 自然阅读停顿、显式等待、节拍冷却，或使用 `--reset-pacing` 清零当前 profile 的连续操作计数 |
| `oone-browser upload --file <path> [--file <path2> ...] [--tab <target_id>] [--ref eN] [--selector <css>]` | `browser_upload` | 纯裸 CDP（`DOM.setFileInputFiles`）本地文件上传，支持 `@eN` 定位或 CSS 选择器，全程零 `Runtime.enable`；自动探针校验注入后绑定数及隐藏输入框无页面响应告警（`hidden_input_no_page_response`） |
| `oone-browser downloads [--action list\|wait\|configure] [--timeout 30]` | `browser_downloads` | 查看隔离下载目录、配置静默下载路径或等待当前下载落盘完成（均在用户数据区内按 profile 隔离） |

> 节拍档位 `--pace` 说明：`auto`（默认，自然感知宏观间隔，连发时温和防突发）、`brisk`（零步间额外停顿但保留动作内拟人微轨迹，适合交互提速）、`stealth`（全套防风控突发限流 + 温和休息 + 拟人驻留）、`none`（跳过全部拟人节拍）。

### 4. 登录态与会话数据迁移（2 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser state export --out <path> [--no-cookies] [--no-storage] [--url <url>]` | `browser_state_export` | 将 Cookie 与 `localStorage`/`sessionStorage` 导出为本机 `0600` 权限 JSON 文件；命令行仅回显条数与域名摘要，**零明文凭证泄露** |
| `oone-browser state import --file <path> [--no-cookies] [--no-storage] [--dry-run] [--allow-external]` | `browser_state_import` | 从本地 JSON 恢复 Cookie 与 Web Storage（零明文回显；对外接日常浏览器默认拦截 `EXTERNAL_STATE_IMPORT_BLOCKED` 附脱敏域名预览，可用 `--dry-run` 预检或 `--allow-external` 显式放行） |

### 5. 人工接管控制门（4 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser pause [--reason <text>]` | `browser_pause` | 挂起控制门，让人工接管浏览器 |
| `oone-browser resume` | `browser_resume` | 将控制权交回 Agent 并唤醒等待中的命令 |
| `oone-browser abort [--reason <text>]` | `browser_abort` | 彻底终止当前 profile 的 Agent 任务 |
| `oone-browser await-resume [--timeout 45]` | `browser_await_resume` | 零 LLM Token 静默等待用户交回（默认分段 45 秒，可用 `--timeout` 或 `OONE_BROWSER_PAUSE_WAIT_TIMEOUT` 调整；仍在暂停返回 `[STILL_PAUSED]` 循环续等，交回返回最新页面与 `[RESUMED]` 强续跑提示） |

### 6. 原生零 DOM 注入覆盖层（3 个）

| CLI 命令 | 对应 MCP 工具 | 说明 |
| :--- | :--- | :--- |
| `oone-browser overlay start [--no-click-takeover]` | `browser_overlay_start` | 启动 Windows / macOS 原生贴合视口微光边、拟人光标与顶部居中接管胶囊（完工后默认 15 秒自动隐身，支持 `OONE_BROWSER_OVERLAY_HOLD_SECONDS` 自定义；暂停态严格按活 Agent 心跳显隐，无 Agent 时自动隐身且点交回立即撤框；默认对系统截图可见，可设 `OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE=1` 排除出系统采集） |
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
| `oone-browser recipe record-start <name> [--url-pattern <pat>] [--description <text>]` | `browser_recipe_record_start` | 开启语义配方录制（零 `Runtime.enable`，仅捕获录制期间通过 OONE CLI/MCP 发出的语义动作与 AX 锚点，输入文本自动参数化为 `{{input_N}}` 绝不落盘明文） |
| `oone-browser recipe record-status` | `browser_recipe_record_status` | 查看当前正在录制的配方草稿状态与已捕获步数 |
| `oone-browser recipe record-stop [--no-save] [--discard]` | `browser_recipe_record_stop` | 停止录制并校验/落盘生成标准 Stage 3 配方（可仅返回 JSON 草稿或丢弃） |

## CLI 专属命令（不注册为 MCP 工具）

| 命令 | 说明 | 为何仅限 CLI |
| :--- | :--- | :--- |
| `oone-browser run [script.py \| -] [-e CODE] [--tab <target_id>] [--json]` | 单进程异步 Python 脚本执行器（原生顶层 `await`、复用 1 条热 CDP 连接、100% 走 `BrowserService` 拟人输入与零 `Runtime.enable`、缓冲输出、遇人工接管硬停清噪并附尾部 1 行只读状态栏） | 面向终端 Agent 将多步循环合并进单进程执行以压缩延迟与 Token |
| `oone-browser daemon start \| status \| stop [--idle-timeout 1800]` | 管理本机轻量常驻守护（macOS/Linux 走 `0600` UDS，Windows 走回环随机端口 + Bearer 令牌） | 用于加速 CLI 多进程调用；MCP Server 自身已是常驻热连接进程 |
| `oone-browser watch [--tab <id> \| --url-pattern <glob>] [--modes nav,title,dom_digest,network] [--region x,y,w,h] [--selector <css>] [--title-regex <re>] [--url-contains <str>] [--ws-url-contains <str>] [--payload-contains <str>] [--payload-exclude <str>] [--min-bytes 64] [--include-region-diff] [--overflow coalesce\|queue] [--max-queue-size 32] [--keep-alive] [--keep-alive-interval 45] [--auto-reconnect] [--reconnect-backoff 2] [--max-reconnect-attempts 0] [--debounce 1.5] [--min-interval 5] [--exec <cmd> \| --exec-json <json>] [--on-health-exec <cmd> \| --on-health-exec-json <json>] [--wake-router <cmd> \| --wake-router-json <json>] [--wake-exec <cmd> \| --wake-exec-json <json>] [--wake-cooldown 15] [--wake-prompt-template <tpl>] [--wake-timeout 180] [--wake-on-health] [--once] [--max-events N]` | 零 LLM 消耗 7×24 页面变化监听器，支持后台标签锁定、局部/标题/WS 过滤、脱敏 diff 摘要、串行队列、保活重连、人工接管静默挂起与交回自动续盯、健康告警及 0 Token 过滤后单轮唤醒外部 Agent（详见 `references/watch-recipes.md`） | 属于长驻流式监听/事件推送进程，与请求-响应式 MCP 工具调用模型不同 |
| `oone-browser mcp [-c] [--transport stdio] [--toolsets all\|core\|minimal\|files,control,...]` | 启动常驻热连接 stdio MCP Server（初始化握手内置默认首选浏览器路由说明与外部网页数据隔离边界提示；默认 `all` 暴露全部 47 个工具；`--toolsets core` 暴露 24 个核心工具；传 `-c`/`--compact` 或设 `OONE_BROWSER_COMPACT=1` 后 `all`/`core`/分组预设均返回超精简文本回包；`--toolsets minimal` 为独立互斥的 5 工具聚合预设，比 `core` 再省 ~69% Schema 词元并默认精简回包，支持 `wait_change` 零轮询变化等待） | 本身即 MCP 服务宿主入口 |

## 错误码与恢复建议

| 退出码 | 错误码 | 含义与推荐恢复动作 |
| :--- | :--- | :--- |
| `2` | `INVALID_ARGS` | 参数、坐标、裁剪区或 `--ref` 编号不合法，修正后重试（如重新 `snapshot`） |
| `10` | `BROWSER_NOT_RUNNING` / `CDP_CONNECTION_FAILED` / `DAEMON_UNAVAILABLE` / `LAUNCH_TIMEOUT` | 浏览器或守护未启动/启动超时/已断连（若报错含 `retry_suppressed: true` 说明请求已发出但未收到回包，先 `status`/`read`/`snapshot` 核实切勿盲目重跑） |
| `10` | `BROWSER_MISSING` | 未找到本机 Chrome/Edge/Brave/Chromium/Arc，传入 `--browser-exe <path>` |
| `10` | `PORT_CONFLICT` | 端口被占用，或同 `profile` 已有存活 Chrome 锁定配置目录（请省略 `--port` 直接复用，或先 `stop`） |
| `11` | `TAB_NOT_FOUND` / `STALE_TARGET` / `ELEMENT_DISABLED` / `ELEMENT_OCCLUDED` / `ASSERTION_FAILED` / `RECIPE_NOT_FOUND` / `RECIPE_STEP_FAILED` | 目标标签关闭、页面世代栅栏过期、控件禁用或被顶栏/浮层遮挡（确认后可 `--force`）、批内 `assert_text` 断言未满足，或配方步骤锚点失效/歧义 |
| `12` | `ACTION_TIMEOUT` / `SCREENSHOT_FAILED` | 操作或截屏超时；**对有状态提交禁止盲目重试**，先 `status` + `read`/`snapshot` 核实现状 |
| `13` | `NEW_TAB_BLOCKED` / `EXTERNAL_STATE_IMPORT_BLOCKED` / `FORBIDDEN_CDP_METHOD` / `RECIPE_PRECONDITION_MISMATCH` | 拦截非点击 URL 新开标签、拒绝向外部日常浏览器静默覆盖登录态（可 `--dry-run` 预检或 `--allow-external` 放行）、物理拦截禁用 CDP 域，或当前页面不满足配方前置网址/必选锚点（零点击退回常规 AI 流程） |
| `13` | `JS_DIALOG_OPEN` | 在 `--dialog-policy manual` 下检测到未处理的浏览器原生弹窗（`alert`/`confirm`/`prompt`），可切回 `dismiss`/`accept` 或交由人工处理 |
| `13` | `EXECUTION_PAUSED` / `EXECUTION_ABORTED` | 人工已暂停或中止执行；`paused` 时可执行 `await-resume` 等待交还，`aborted` 时彻底停止 |
| `14` | `LOCK_TIMEOUT` | 同 profile 正有其他命令执行中（默认 60s 超时），等待片刻后再试 |
| `20` | `MCP_DEPENDENCY_MISSING` / `MCP_DEPENDENCY_INCOMPATIBLE` / `WATCH_CALLBACK_FAILED` / `INTERNAL_ERROR` | 未安装 `[mcp]` 扩展或版本不兼容、`watch` 回调执行失败/超时，或未分类内部错误 |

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
- 语义锚点 `anchor` 支持字段：`role`、`name`、`name_contains`、`nth`、`allow_disabled`（默认 `false`）。
- 若目标按钮掉出当前视口，回放引擎会自动平滑滚动将其带入视野再点击；异步弹窗默认最多短等待 `wait_for_anchor_seconds: 3.0` 秒。
