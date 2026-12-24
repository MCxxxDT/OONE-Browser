# oone-browser CLI 参考手册（v0.4.1）

## 全局选项

- `--profile <name>`：逻辑配置隔离名（默认 `default`），每个 profile 独立拥有状态库、快照缓存、守护进程通信端点与托管浏览器配置目录。
- `--port <int>` / `--cdp-http <url>`：显式指定本地 `127.0.0.1` CDP 调试端点。
- `--data-dir <path>`：覆盖运行态根目录（也支持环境变量 `OONE_BROWSER_DATA_DIR`）。
- `--fast`：跳过物理拟人等待（仅用于离线测试或显式低敏快模式）。
- `--no-daemon`：绕过已运行的本机 profile 守护进程，直接执行。
- `--on-pause <wait|fail>`：遇到用户人工介入暂停时，默认 `wait`（释放锁并零 Token 静默等待交还，不断对话）；传入 `fail` 则立即返回退出码 `13`。
- `--pause-wait-timeout <seconds>`：`--on-pause wait` 最大静默等待时长（默认 `600` 秒）。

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
    "resumed_from_pause": false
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

## Stage 1 & Stage 2 核心子命令速查

| 命令 | 说明 |
| :--- | :--- |
| `oone-browser snapshot [--all] [--include-offscreen] [--include-elements] [--max-elements 120]` | 零 `Runtime.enable` 紧凑 AX 树快照，生成 `@eN` 文本列表并持久化精确 CSS 包围盒至 `state.db`（默认省略冗长 `elements` 明细数组再省 ~90% Token，需要时加 `--include-elements`） |
| `oone-browser click/type/scroll --ref eN` | 按最新快照编号执行拟人贝塞尔物理操作（自动带框内微抖动并同步驱动原生光标覆盖层；Windows PowerShell 中请写 `--ref e3` 或单引号 `'@e3'`，勿裸写 `@e3`） |
| `oone-browser batch --stdin \| --steps <json> \| --steps-file <path> [--continue-on-error]` | 单进程、单 WebSocket、单互斥锁顺序执行多步动作流（支持中途被人工接管秒停并等待恢复） |
| `oone-browser daemon start \| status \| stop [--idle-timeout 1800]` | 跨平台本地轻守护（macOS/Linux 用 `0600` Unix Domain Socket，Windows 用 `127.0.0.1` 随机端口+令牌） |
| `oone-browser overlay start \| status \| stop [--no-click-takeover]` | Windows / macOS 原生零 DOM 注入可视化覆盖层（发光蓝边、移动光标标签、可拖动「接管 / 交回 Agent / 终止任务」胶囊、一碰即停；`start` 时桌面端自动启用，可用 `--no-overlay` 关闭） |
| `oone-browser recipe save \| list \| show \| delete \| patch \| run` | 高频固定流程 0 Token 配方管理与拟人回放（默认强校验前置网址与语义锚点、不可逆步停手确认；人工接管交回默认 `--after-takeover handoff` 交由 AI 复核，绝不盲跑旧计划） |
| `oone-browser pause / resume / abort / await-resume` | 人工接管控制门管理与零 Token 静默等待唤醒 |

## 错误码与恢复建议

| 退出码 | 错误码 | 含义与推荐恢复动作 |
| :--- | :--- | :--- |
| `2` | `INVALID_ARGS` | 参数、坐标、裁剪区或 `--ref` 编号不合法，修正后重试（如重新 `snapshot`） |
| `10` | `BROWSER_NOT_RUNNING` / `CDP_CONNECTION_FAILED` / `DAEMON_UNAVAILABLE` | 浏览器或守护未启动/已断连，执行 `oone-browser start` 或 `daemon start` |
| `10` | `BROWSER_MISSING` | 未找到本机 Chrome/Edge/Brave/Chromium/Arc，传入 `--browser-exe <path>` |
| `10` | `PORT_CONFLICT` | 端口被占用，或同 `profile` 已有存活 Chrome 锁定配置目录（请省略 `--port` 直接复用，或先 `stop`） |
| `11` | `TAB_NOT_FOUND` / `STALE_TARGET` / `RECIPE_NOT_FOUND` / `RECIPE_STEP_FAILED` | 目标标签关闭、快照失效，或配方某步语义锚点在当前页缺失/歧义（`RECIPE_STEP_FAILED` 会附带最新 `current_snapshot_text` 与 `remaining_steps` 供 AI 自愈并 `recipe patch`） |
| `12` | `ACTION_TIMEOUT` / `SCREENSHOT_FAILED` | 操作或截屏超时；**对有状态提交禁止盲目重试**，先 `status` + `snapshot`/`screenshot` 核实现状 |
| `13` | `NEW_TAB_BLOCKED` / `RECIPE_PRECONDITION_MISMATCH` | 拦截非点击 URL 新开标签，或当前页面不满足配方前置网址/必选锚点（零点击退回常规 AI 流程，防不固定任务误跑固定配方） |
| `13` | `EXECUTION_PAUSED` / `EXECUTION_ABORTED` | 人工已暂停或中止执行；`paused` 时可执行 `await-resume` 等待交还，`aborted` 时彻底停止 |
| `14` | `LOCK_TIMEOUT` | 同 profile 正有其他命令执行中（默认 60s 超时），等待片刻后再试 |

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
- 语义锚点 `anchor` 支持字段：`role`（如 `button`/`link`/`textbox`/`clickable`/`card`）、`name`（精确匹配）、`name_contains`（包含匹配，推荐用于带动态数字的按钮如 `未读(99+)`）、`nth`（多匹配时的 0 基索引）、`allow_disabled`（默认 `false`）。
- 若目标按钮掉出当前视口，回放引擎会自动平滑滚动将其带入视野再点击；异步弹窗默认最多短等待 `wait_for_anchor_seconds: 3.0` 秒。
