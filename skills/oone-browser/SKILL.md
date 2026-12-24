---
name: oone-browser
description: >-
  面向多模态 Coding Agent 的跨平台（Windows / macOS / Linux）原生 CDP 浏览器交互工具与操作纪律规范。
  支持零 Runtime.enable 隔离世界防风控、紧凑 AX 语义快照与 @eN 拟人点击、单进程 batch 批执行、
  跨平台常驻轻守护、Windows/macOS 零 DOM 注入原生可视化覆盖层（蓝光边/实时光标/一键接管/一碰即停）、
  零 Token 人工接管等待续跑、高频固定流程 0 Token 配方回放与自愈，以及通用页面变化监听。
metadata:
  version: "0.5.0"
  owner: OONE
---

# oone-browser

面向多模态 Coding Agent 的通用跨平台原生 CDP 浏览器交互与安全护栏规范：坚持**原厂 Chrome/Edge/Brave/Arc**、**零 `Runtime.enable` 与隔离世界执行**、**高保真拟人键鼠与自然节拍**、**低 Token 语义快照 + 按需局部截屏**与**零 LLM 通用变化监听**。

## 适用边界（与 `oone-humanize` 区分）

- **选用 `oone-browser`**：需要端到端管理本机 Chrome/Edge/Brave/Arc 连接、通过 `snapshot` 省 Token 定位或 `screenshot` 视觉识图执行拟人操作、单进程 `batch` 批执行、显式置前移交与无缝等待恢复，或使用通用 `watch` 监听唤醒单轮 Agent。
- **选用 `oone-humanize`**：已经在 `ego-browser`（TaskSpace）或自定义 Node.js CDP 脚本中运行，只需要引入纯 JS 拟人键鼠算法库时使用。

## 核心操作纪律（必须遵守）

1. **先复用、单实例、不乱开窗**：
   - 优先调用纯只读 `oone-browser status` 确认连接与当前 `page_tab_count` / `window_count`；未连接时再调用 `oone-browser start`（工具会自动按配置目录查活防止重复拉起多窗口）。
   - 多步连续任务推荐先启动本机轻量守护进程 `oone-browser daemon start`，大幅降低冷启延迟并减少 Windows 终端窗口闪现。
   - 日常操作通过原生焦点模拟执行，**不要无故调用 `show` 抢占用户前台焦点**。
2. **严禁站内“非点击式 URL 新开标签页”**：
   - 进入目标网站后，**严禁使用 `navigate --new-tab` 或直接 URL 瞬移方式凭空新开第 2 个标签页**（无点击手势、无来源页 `Referer`，极易触发强风控异常检测；工具默认已硬拦截 `NEW_TAB_BLOCKED`）。
   - 站内切换页面一律像真人一样点击页面里的导航、按钮或链接；每次交互后留意返回元数据中的 `page_tab_count` 与 `new_tabs_opened`。
3. **优先 `snapshot` + `--ref eN`（省 80%–90% Token、治密集控件点偏），视觉截屏按需局部裁剪**：
   - 常规表单、日期选择器、下拉框与按钮定位，优先执行 `oone-browser snapshot` 获取超短 `@eN` 文本快照（默认省略冗余明细数组以极度省 Token，完整坐标已持久化到本地供 `--ref` 检索；程序需要详细数组时可传 `--include-elements`），再用 `click --ref eN` / `type --ref eN` 执行**带安全框内抖动的拟人物理点击**（禁止对密集按钮滥用 `--no-jitter` 反复点同一像素）。
   - **Windows PowerShell 防踩坑**：PowerShell 会将裸写的 `@e3` 当成变量展开吃掉，命令行一律优先写 `--ref e3`（省略 `@`）或加单引号 `--ref '@e3'`。
   - 遇到 Canvas、验证码、图文排版确认或无语义控件时，再调用 `oone-browser screenshot`（二次核验优先用 `--clip x,y,width,height --format jpeg --quality 85`）。
   - 连续填表等多步逻辑动作优先打包为一次 `oone-browser batch --stdin`，减少多轮对话上下文重复发送与进程冷启。
4. **遵守自然人机节拍与结果复核**：
   - 保持默认 `--pace auto`，尊重 `meta.next_recommended_cooldown_seconds` 建议（工具在连续 10 步未休息时亦会自动插入温和换气停顿）；输入长文本或敏感内容时优先使用 `--stdin` 或 `--text-file`。
   - **动作后必复核**：关键点击或提交后，通过 `snapshot` / `status` 或局部 `--clip` 截图确认结果已生效；结果不确定时**严禁对有状态提交盲目重试**。
5. **零 DOM 注入原生覆盖层、一碰即停与零 Token 等待（绝不轻易断对话）**：
   - 在 Windows / macOS 桌面环境下，`oone-browser start` 默认自动贴合原生零 DOM 注入覆盖层（发光蓝边、随拟人曲线移动的 Agent 光标与状态标签、底部可拖动 `接管 / 交回 Agent / 终止任务` 控制胶囊；默认系统级排除出屏幕采集防止视觉模型自看误认；可用 `--no-overlay` 关闭，或 `oone-browser overlay start|status|stop` 独立控制）。
   - 用户直接点击浏览器页面（一碰即停）、在受控浏览器前台 0.8 秒内双击 `Esc` 急停或点底部 `接管` 按钮时，工具平滑停手并进入零 Token 静默挂起等待；点底部 `交回 Agent` 按钮即可唤醒原对话继续执行。
   - 遇到**登录、扫码、二次认证、人机校验、支付/资金确认或高风险提交**时，立即停手，调用 `oone-browser show` 置前、执行 `oone-browser pause --reason "manual_step"`，告知用户需完成的操作并执行 `oone-browser await-resume` 静默等待（零 Token 消耗、不断对话）。
   - **一旦命令返回 `paused_and_resumed: true`（`action_skipped_for_recheck: true`），必须先重新执行 `snapshot` 或 `screenshot` 核对最新页面状态，严禁按暂停前的旧坐标/旧 `@eN` 盲目重试！**
6. **高频固定流程配方（`recipe`）严格白名单纪律（严禁误用于不固定任务！）**：
   - **严禁把 `recipe` 用于不固定、探索性、一次性或结构多变的任务**！面对非固定任务，一律使用正常的 `snapshot` / `batch` / `screenshot` 实时决策流程。
   - 只有当用户明确确认属于**高频重复、结构稳定的固定流程**（如每日固定报表导出、固定结构批量录入）时，才将稳定步骤与语义锚点保存为配方，并用 `oone-browser recipe run` 执行 0 Token 拟人回放（开跑前会自动硬校验网址前缀与必选锚点，不匹配零点击退回 AI）。
   - **配方中途被人工接管后的安全铁律**：配方回放期间照样支持“一碰即停”与底部 `接管` 按钮；当用户点 `交回 Agent` 后，默认策略 `--after-takeover handoff` **绝不盲目继续跑旧计划**，而是直接返回 `interrupted_by_takeover`、接管前后页面变化、已完成步数、剩余步骤与最新紧凑快照，必须由 Agent 先审视用户是否已经改变了页面/替你完成了部分步骤，再决定人工接续或用 `--start-step N` 续跑；不可逆提交步骤请标注 `irreversible: true`（默认执行前自动停手确认）。
7. **单轮轻量退出（防长驻空转）**：
   - 被 `watch` 唤醒的单轮任务完成后立即退出释放上下文；持续监听统一交给 `oone-browser watch`。

## 常用命令速查

```powershell
# 0. 可选：启动本机轻量常驻守护（macOS/Linux 走 UDS，Windows 走本机回环密钥，提速消闪现）
oone-browser daemon start

# 1. 启动或接管浏览器（默认单实例防多窗；屏蔽崩溃恢复气泡）
oone-browser start --url "https://example.com"
oone-browser start --managed

# 2. 纯只读状态与标签页核查（含 page_tab_count / window_count）
oone-browser status
oone-browser tabs
oone-browser tab <target_id>

# 3. 零 Runtime.enable 紧凑语义快照 + @eN 拟人交互（省 Token、精准命中；PowerShell 下写 e3 或 '@e3' 防 @ 展开）
oone-browser snapshot
oone-browser click --ref e3
"需要输入的文本" | oone-browser type --stdin --ref e2 --clear
oone-browser scroll --dy 500 --ref e1

# 4. 单进程多步批执行（一轮对话完成多步表单）
'[{"op":"snapshot"},{"op":"click","ref":"@e1"},{"op":"wait","seconds":1.0}]' | oone-browser batch --stdin

# 5. 按需截屏（优先局部裁剪 JPEG 省视觉 Token）
oone-browser screenshot --clip 120,80,600,360 --format jpeg --quality 85

# 6. 显式人工接管、零 DOM 覆盖层控制与零 Token 等待恢复（不断对话）
oone-browser overlay status
oone-browser overlay start
oone-browser overlay stop
oone-browser show
oone-browser pause --reason "user_login"
oone-browser await-resume
# 用户完成后（或直接点击浏览器底部悬浮胶囊上的「交回 Agent」）：
oone-browser resume

# 7. 高频固定流程 0 Token 配方回放与改版自愈（严禁用于非固定/探索性任务！）
oone-browser recipe list
oone-browser recipe run daily_export --var date=2026-12-24 --dry-run
oone-browser recipe run daily_export --var date=2026-12-24
# 若网页改版导致第 2 步锚点失效，修补单步后从该步续跑：
oone-browser recipe patch daily_export --step 2 --anchor-json '{"role":"button","name":"导出报表"}'
oone-browser recipe run daily_export --var date=2026-12-24 --start-step 2

# 8. 零 LLM 消耗通用页面变化监听
oone-browser watch --modes nav,title,dom_digest --debounce 1.5 --min-interval 5 --once

# 9. 结束会话与关闭守护（外部浏览器绝不强杀）
oone-browser stop
oone-browser daemon stop
```

## 响应结构与错误处理

- 每条命令均在 `stdout` 输出单一 UTF-8 JSON 对象：`{ok, command, profile, data, meta, error}`；`meta` 始终包含 `visibility`、`ownership`、`page_tab_count`、`window_count`、`new_tabs_opened`、`resumed_from_pause`。
- 常见退出码：`0` 成功、`2` 参数错误、`10` 浏览器/守护未启动或端口冲突、`11` 标签页或快照 `@eN` 失效、`12` 动作或截图超时、`13` 人工暂停/中止或策略拦截（含 `NEW_TAB_BLOCKED`）、`14` 并发锁超时。
- 完整参数与回调配方请按需查阅：
  - `references/cli-reference.md`
  - `references/watch-recipes.md`
