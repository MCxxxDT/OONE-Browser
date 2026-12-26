---
name: oone-browser
description: >-
  面向多模态 Coding Agent 的跨平台（Windows / macOS / Linux）原生 CDP 浏览器交互工具与操作纪律规范。
  支持零 Runtime.enable 隔离世界防风控、紧凑 AX 语义快照与 @eN 拟人点击、单进程 batch 批执行、
  跨平台常驻轻守护、Windows/macOS 零 DOM 注入原生可视化覆盖层（蓝光边/实时光标/一键接管/一碰即停）、
  零 Token 人工接管等待续跑、高频固定流程 0 Token 配方回放与自愈，以及通用页面变化监听。
metadata:
  version: "0.11.1"
  owner: OONE
---

# oone-browser

面向多模态 Coding Agent 的通用跨平台原生 CDP 浏览器交互与安全护栏规范：坚持**原厂 Chrome/Edge/Brave/Arc**、**零 `Runtime.enable` 与隔离世界执行**、**高保真拟人键鼠与自然节拍**、**低 Token 语义快照 + 按需局部截屏**与**零 LLM 通用变化监听**。

## 配套 Skill 分工

- **`skills/oone-browser/`（本手册）**：端到端管理本机 Chrome/Edge/Brave/Arc 连接、零 `Runtime.enable` `snapshot --since` / `read` / `batch` / `recipe`、显式置前移交与零 Token 人工接管等待、以及 `watch` 变化监听。
- **[`skills/human-browser-input/`](../human-browser-input/SKILL.md)**：通道无关的独立拟人输入纪律与轨迹节拍规范（可用于任意底层浏览器控制脚本或工具）。

## 核心操作纪律（必须遵守）

1. **先复用、单实例、不乱开窗**：
   - 优先调用纯只读 `oone-browser status` 确认连接与当前 `page_tab_count` / `window_count`；未连接时再调用 `oone-browser start`（工具会自动按配置目录查活防止重复拉起多窗口）。
   - 多步连续任务推荐先启动本机轻量守护进程 `oone-browser daemon start`，大幅降低冷启延迟并减少 Windows 终端窗口闪现；MCP 客户端按需使用 `oone-browser mcp --toolsets core` 可将工具 Schema 词元降低约 47%。
   - 日常操作通过原生焦点模拟执行，**不要无故调用 `show` 抢占用户前台焦点**。
2. **严禁站内“非点击式 URL 新开标签页”**：
   - 进入目标网站后，**严禁使用 `navigate --new-tab` 或直接 URL 瞬移方式凭空新开第 2 个标签页**（无点击手势、无来源页 `Referer`，极易触发强风控异常检测；工具默认已硬拦截 `NEW_TAB_BLOCKED`）。
   - 页面跳转支持 `--wait-until auto|complete|interactive|domcontentloaded|snapshot-ready`（默认 `auto` 遇到广告长连接仍可在已渲染时 `partial` 返回可用页面）。
   - 站内切换页面一律像真人一样点击页面里的导航、按钮或链接；每次交互后留意返回元数据中的 `page_tab_count` 与 `new_tabs_opened`。
3. **单轮高效闭环纪律（增量快照 `--since` + `read` 优先于截屏 + `batch` 一次打包编排）**：
   - **同页多步优先增量快照（`snapshot --since <snapshot_id|last>`）**：首次全量 `snapshot` 获取页面基线后，同一页面（含 SPA 弹窗、抽屉、局部刷新）的后续观察一律传 `--since last` 或上一次的 `snapshot_id`，工具会**保持既有 `@eN` 编号稳定**，只回传新增（`+`）、变更（`~`）和消失（`-`）控件，未变化控件不重复占用上下文，典型多步场景可再省 80%–90% 词元；若网址或标签切换会自动退回全量快照。
   - **能用 `read` 和 `snapshot` 读清的文字，绝不截屏看图！** 遇到需要阅读右侧详情栏、弹窗正文、表格数据或核对发送结果时，直接调用 `oone-browser read --region x,y,w,h`（约 30ms、极省 Token、零视觉往返），仅在 Canvas、验证码或需要确认视觉排版时才调用 `screenshot`。
   - **优先多步 `batch` 编排，减少一步一问的 LLM 往返**：凡可在同一页面连续规划的动作（如填写多格表单、点开弹窗后等待文案并断言、末尾附带 `{"op": "snapshot", "since": "last"}` 或 `read`），一律打包成一次 `oone-browser batch`；Agent 自身思考已天然承担宏观节奏，工具侧在 `--pace auto`（间隔 >= 1.5s）或 `--pace brisk` 下不会在步间叠加人工 sleep，仅保留动作内微观拟人，既像真人突发操作又极速省往返。
   - 常规控件定位优先 `snapshot` + `--ref eN`（PowerShell 下写 `--ref e3` 或 `'@e3'`）；Windows PowerShell 传递含中文的多步 `batch` 或长文本时，优先用文件工具写 UTF-8 文件并传 `--steps-file` / `--text-file`，避免 PowerShell 管道编码截断。
   - 遇到 Canvas、验证码或排版核验再用 `screenshot`（二次核验优先 `--clip x,y,width,height --format jpeg --quality 85`，已滚动页面自动按当前视口坐标裁剪）。
   - 多步重复实机操作推荐派发**轻量执行档位子代理**（如 `flash` 档位）调用 `batch`，避免重思考模型在机械步骤上空耗等待时间。
4. **遵守自然人机节拍、文件/状态安全与结果复核**：
   - 保持默认 `--pace auto`（需快速交互可选 `--pace brisk` 跳过步间人为停顿而保留动作内拟人微轨迹；强风控场景可选 `--pace stealth` 启用完整节拍与阅读停留），尊重 `meta.next_recommended_cooldown_seconds` 建议；输入长文本或敏感内容时优先使用 `--stdin` 或 `--text-file`。
   - **文件、登录态与只读诊断**：文件上传使用 `upload`（纯 CDP 零注入），下载使用 `downloads`（隔离目录），登录态迁移使用 `state export/import`（本地 `0600` 落盘且绝不在 stdout 回显明文凭证），排查接口/报错使用 `logs`（零 `Runtime.enable`/`Console.enable` 脱敏诊断）。
   - **动作后必复核**：关键点击或提交后，通过 `snapshot` / `status` 或局部 `--clip` 截图确认结果已生效；结果不确定时**严禁对有状态提交盲目重试**。
5. **零 DOM 注入原生覆盖层、一碰即停与零 Token 等待（绝不轻易断对话）**：
   - 在 Windows / macOS 桌面环境下，`oone-browser start` 默认自动贴合原生零 DOM 注入覆盖层（发光蓝边、随拟人曲线移动的 Agent 光标与状态标签、底部可拖动 `接管 / 交回 Agent / 终止任务` 控制胶囊；默认系统级排除出屏幕采集防止视觉模型自看误认；可用 `--no-overlay` 关闭，或 `oone-browser overlay start|status|stop` 独立控制；Linux 端自动优雅降级，核心 CLI/MCP/CDP/守护完整可用）。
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

# 3. 零 Runtime.enable 紧凑语义快照（含增量 --since）+ 毫秒级区域文本速读 + @eN 拟人交互
oone-browser snapshot
oone-browser snapshot --since last
oone-browser read --region 410,65,830,680 --max-chars 3000
oone-browser click --ref e3
"需要输入的文本" | oone-browser type --stdin --ref e2 --clear
oone-browser scroll --dy 500 --ref e1

# 4. 单进程单轮批执行（支持 match 语义点击 + wait_text 条件等待 + assert_text 防错断言 + read 速读；Windows 含中文推荐 --steps-file）
oone-browser batch --steps-file steps.json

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

# 7. 高频固定流程 0 Token 配方录制、回放与改版自愈（严禁用于非固定/探索性任务！）
oone-browser recipe record-start daily_export
# ……执行通过 OONE 发出的常规拟人操作（不含人手直接点击浏览器），输入自动参数化为 {{input_N}} 零明文落盘……
oone-browser recipe record-stop
oone-browser recipe list
oone-browser recipe run daily_export --var date=2026-12-24 --dry-run
oone-browser recipe run daily_export --var date=2026-12-24 --confirm-policy by_risk
# 若网页改版导致第 2 步锚点失效，修补单步后从该步续跑：
oone-browser recipe patch daily_export --step 2 --anchor-json '{"role":"button","name":"导出报表"}'
oone-browser recipe run daily_export --var date=2026-12-24 --start-step 2

# 8. 文件上传下载、登录态安全导出导入与零注入只读日志
oone-browser upload --file ./report.pdf --selector "input[type='file']"
oone-browser downloads --action list
oone-browser state export --out ./session_state.json
oone-browser state import --file ./session_state.json
oone-browser logs --status-min 400 --limit 30

# 9. 零 LLM 消耗通用页面变化监听
oone-browser watch --modes nav,title,dom_digest --debounce 1.5 --min-interval 5 --once

# 10. 结束会话与关闭守护（外部浏览器绝不强杀）
oone-browser stop
oone-browser daemon stop
```

## 响应结构与错误处理

- 每条命令均在 `stdout` 输出单一 UTF-8 JSON 对象：`{ok, command, profile, data, meta, error}`；`meta` 始终包含 `visibility`、`ownership`、`page_tab_count`、`window_count`、`new_tabs_opened`、`resumed_from_pause`、`main_world_fallback`、`dialogs_handled`。
- 原生 JS 弹窗（`alert`/`confirm`/`prompt`）默认按 `--dialog-policy dismiss` 毫秒级自动取消并在 `meta.dialogs_handled` 中上报弹窗内容（可选 `--dialog-policy accept` 或 `--dialog-policy manual` 快速失败返回 `JS_DIALOG_OPEN`），避免页面卡死超时。
- 常见退出码：`0` 成功、`2` 参数错误、`10` 浏览器/守护未启动或端口冲突、`11` 标签页或快照 `@eN` 失效、`12` 动作或截图超时、`13` 人工暂停/中止或策略拦截（含 `NEW_TAB_BLOCKED`、`JS_DIALOG_OPEN`、`RECIPE_PRECONDITION_MISMATCH`）、`14` 并发锁超时。
- 完整参数与回调配方请按需查阅：
  - `references/cli-reference.md`
  - `references/watch-recipes.md`
