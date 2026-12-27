---
name: oone-browser
description: >-
  面向多模态 Coding Agent 的跨平台（Windows / macOS / Linux）原生 CDP 浏览器交互工具与操作纪律规范。
  支持零 Runtime.enable 隔离世界防风控、紧凑 AX 语义快照与 @eN 拟人点击/悬停、按标签分槽隔离与多标签协同、
  字体混淆精确裁剪坐标（pua_spans）、单进程 batch 批执行、跨平台常驻轻守护、
  Windows/macOS 零 DOM 注入原生可视化覆盖层（贴合微光边/实时光标/一键接管/一碰即停）、
  零 Token 人工接管等待续跑、高频固定流程 0 Token 配方回放与自愈，以及 7×24 后台标签锁定变化监听与健康告警。
metadata:
  version: "0.12.0"
  owner: OONE
---

# oone-browser

面向多模态 Coding Agent 的通用跨平台原生 CDP 浏览器交互与安全护栏规范：坚持**原厂 Chrome/Edge/Brave/Arc**、**零 `Runtime.enable` 与隔离世界执行**、**高保真拟人键鼠与自然节拍**、**低 Token 语义快照 + 字体混淆精准微裁 + 按需局部截屏**与**零 LLM 7×24 通用变化监听**。

## 配套 Skill 分工

- **`skills/oone-browser/`（本手册）**：端到端管理本机 Chrome/Edge/Brave/Arc 连接、零 `Runtime.enable` `snapshot --since` / `read` / `batch` / `recipe`、多标签 `--tab` / `tab close`、显式置前移交与零 Token 人工接管等待、以及 7×24 `watch` 变化监听与健康告警。
- **[`skills/human-browser-input/`](../human-browser-input/SKILL.md)**：通道无关的独立拟人输入纪律与轨迹节拍规范（可用于任意底层浏览器控制脚本或工具）。

## 核心操作纪律（必须遵守）

1. **先复用、单实例、多标签按槽隔离不抢焦**：
   - 优先调用纯只读 `oone-browser status` 确认连接与当前 `page_tab_count` / `window_count`；未连接时再调用 `oone-browser start`（工具会自动按配置目录查活防止重复拉起多窗口）。
   - 多步连续任务推荐先启动本机轻量守护进程 `oone-browser daemon start`，大幅降低冷启延迟并减少 Windows 终端窗口闪现；MCP 客户端按需使用 `oone-browser mcp --toolsets core` 可大幅降低工具 Schema 词元占用。
   - **多标签协同**：快照缓存按 `target_id` 自动分槽隔离，切回已拍过快照的标签不会误报 `STALE_TARGET`；所有标签级命令均支持 `--tab <target_id>` 直接定向操作后台标签，清理多余标签用 `oone-browser tab close <target_id>`；`tab <target_id>` 在浏览器最小化状态下默认不强行恢复前台焦点。
   - 日常操作通过原生焦点模拟执行，**不要无故调用 `show` 抢占用户前台焦点**。
2. **严禁站内“非点击式 URL 新开标签页”**：
   - 进入目标网站后，**严禁使用 `navigate --new-tab` 或直接 URL 瞬移方式凭空新开第 2 个标签页**（无点击手势、无来源页 `Referer`，极易触发强风控异常检测；工具默认已硬拦截 `NEW_TAB_BLOCKED`）。
   - 页面跳转支持 `--wait-until auto|complete|interactive|domcontentloaded|snapshot-ready`（默认 `auto` 遇到广告长连接仍可在已渲染时 `partial` 返回可用页面）。
   - 站内切换页面一律像真人一样点击页面里的导航、按钮或链接；若点击自然弹出了新标签，在 `batch` 中可对后续步骤开启 `follow_new_tab: true` 自动切入新标签，或观察 `meta.new_tabs_opened` 后用 `--tab <target_id>` 精准操作。
3. **单轮高效闭环纪律（增量快照 `--since` + `read` 优先 + 加密字体精准微裁 + `batch` 打包编排）**：
   - **同页多步优先增量快照（`snapshot --since <snapshot_id|last>`）**：首次全量 `snapshot` 获取页面基线后，同一页面（含 SPA 分屏、弹窗、抽屉、局部刷新）的后续观察一律传 `--since last` 或上一次的 `snapshot_id`，工具会**保持既有 `@eN` 编号跨区稳定**，并自动感知可见正文变化（输出 `[CONTENT]`）与扫描选项变更自动回退全量，典型多步场景可省 80%–90% 词元。
   - **识别弹窗遮罩**：若 `snapshot` 顶部出现 `[OVERLAY]` 提示，说明全屏弹窗或新手引导遮罩盖住了底层页面，请优先点击浮层内的关闭/确认按钮解除遮罩，再操作底层控件。
   - **能用 `read` 和 `snapshot` 读清的文字，绝不截屏看图！** 遇到需要阅读右侧详情栏、弹窗正文、内嵌子页或表格数据时，直接调用 `oone-browser read --region x,y,w,h`（约 30ms、极省 Token，已内置隐藏 DOM / 水平隐藏轮播过滤与 `loading`/`ready_state` 状态提示）。
   - **WebFont 私有区加密数字（PUA）精准微裁**：当 `read` 或 `snapshot` 返回 `font_obfuscation_detected: true` 时，说明页面用自定义字体混淆了数字，工具会一并返回每处加密文本的精确视口框 `pua_spans: [{raw_text, bbox: [x,y,w,h]}]`；只需将对应 `bbox` 传给 `screenshot --clip` 截取极小数字条识图即可，切勿整页截屏浪费 Token。
   - **优先多步 `batch` 编排，减少一步一问的 LLM 往返**：凡可在同一页面连续规划的动作（支持 `click`/`hover`/`type`/`key`/`scroll`/`wait`/`wait_text`/`assert_text`/`read`/`snapshot`/`screenshot`/`status`，`region`/`clip` 兼容字符串与 `[x,y,w,h]` 数组，支持 `follow_new_tab: true`），一律打包成一次 `oone-browser batch`；子步失败中断时外层统一返回 `ok: false` 与非零退出码。
   - 需要触发 `:hover` 悬浮菜单时优先用 `oone-browser hover --ref eN`（或批内 `{"op": "hover", "ref": "eN"}`）。
   - 常规控件定位优先 `snapshot` + `--ref eN`（PowerShell 下写 `--ref e3` 或 `'@e3'`）；Windows PowerShell 传递含中文的多步 `batch` 或长文本时，优先用文件工具写 UTF-8 文件并传 `--steps-file` / `--text-file`。
   - 遇到 Canvas、验证码或排版核验再用 `screenshot`（二次核验优先 `--clip x,y,width,height --format jpeg --quality 85`，已滚动页面自动按当前视口坐标裁剪）。
4. **遵守自然人机节拍、文件/状态安全与只读诊断**：
   - 保持默认 `--pace auto`（需快速交互可选 `--pace brisk`；强风控场景可选 `--pace stealth`；新一轮独立会话前可用 `oone-browser wait --reset-pacing` 重置连续操作计数）。输入长文本或敏感内容时优先使用 `--stdin` 或 `--text-file`。
   - **文件、登录态与只读诊断**：文件上传使用 `upload`（纯 CDP 零注入），下载使用 `downloads`（隔离目录），登录态迁移使用 `state export/import`（本地 `0600` 落盘且绝不在 stdout 回显明文凭证），排查接口/报错使用 `logs`（支持 `--initiator fetch,xhr` 自动兼容 `xmlhttprequest`、`--exclude-url` 屏蔽埋点噪声、`spa_route_changed` 提示，全程零 `Runtime.enable`/`Console.enable` 并自动脱敏凭据与身份标识参数）。
   - **动作后必复核**：关键点击或提交后，通过 `snapshot --since last` / `read` 或局部 `--clip` 截图确认结果已生效；结果不确定时**严禁对有状态提交盲目重试**。
5. **零 DOM 注入原生覆盖层、一碰即停与零 Token 等待（绝不轻易断对话）**：
   - 在 Windows / macOS 桌面环境下，`oone-browser start` 默认自动贴合原生零 DOM 注入覆盖层（精准贴合浏览器视口的微光边、随拟人曲线移动的 Agent 光标与顶部居中状态胶囊；默认对系统截图可见方便复盘，如需从系统录屏/截屏隐藏可设环境变量 `OONE_BROWSER_OVERLAY_EXCLUDE_CAPTURE=1`；可用 `--no-overlay` 关闭，或 `oone-browser overlay start|status|stop` 独立控制；Linux 端自动优雅降级）。
   - 用户直接点击浏览器页面（一碰即停）、在受控浏览器前台 0.8 秒内双击 `Esc` 急停或点顶部 `接管` 按钮时，工具平滑停手并进入零 Token 静默挂起等待；点 `交回 Agent` 按钮即可唤醒原对话继续执行。
   - 遇到**登录、扫码、二次认证、人机校验、支付/资金确认或高风险提交**时，立即停手，调用 `oone-browser show` 置前、执行 `oone-browser pause --reason "manual_step"`，告知用户需完成的操作并执行 `oone-browser await-resume` 静默等待（零 Token 消耗、不断对话）。
   - **一旦命令返回 `paused_and_resumed: true`（`action_skipped_for_recheck: true`），必须先重新执行 `snapshot` 或 `screenshot` 核对最新页面状态，严禁按暂停前的旧坐标/旧 `@eN` 盲目重试！**
6. **高频固定流程配方（`recipe`）严格白名单纪律（严禁误用于不固定任务！）**：
   - **严禁把 `recipe` 用于不固定、探索性、一次性或结构多变的任务**！面对非固定任务，一律使用正常的 `snapshot` / `batch` / `screenshot` 实时决策流程。
   - 只有当用户明确确认属于**高频重复、结构稳定的固定流程**时，才将稳定步骤与语义锚点保存为配方，并用 `oone-browser recipe run` 执行 0 Token 拟人回放。
   - **配方中途被人工接管后的安全铁律**：默认策略 `--after-takeover handoff` 绝不盲目继续跑旧计划，而是返回 `interrupted_by_takeover`、接管前后页面变化与最新紧凑快照供 Agent 复核后再决定是否 `--start-step N` 续跑；不可逆提交步骤请标注 `irreversible: true`。
7. **7×24 全天后台盯屏监听与单轮轻量退出**：
   - 持续盯屏统一交给零 LLM 消耗的 `oone-browser watch`：支持 `--tab <id>` / `--url-pattern <glob>` 锁定后台标签并多标签并发值守；用 `--region` / `--selector` / `--title-regex` 或 `--ws-url-contains` / `--payload-contains` / `--payload-exclude` 精准过滤杂讯与心跳包（推送帧原文仅在内存匹配绝不回显）；限定区域后可加 `--include-region-diff` 获取脱敏前后变化摘要；长跑可加 `--overflow coalesce|queue`、`--keep-alive`、`--auto-reconnect` 与 `--on-health-exec` / `--on-health-exec-json` 接收断连/掉登/验证弹窗健康告警。
   - 被 `watch` 唤醒的单轮任务完成后立即退出释放上下文。

## 常用命令速查

```powershell
# 0. 可选：启动本机轻量常驻守护（macOS/Linux 走 UDS，Windows 走本机回环密钥，提速消闪现）
oone-browser daemon start

# 1. 启动或接管浏览器（默认单实例防多窗；屏蔽崩溃恢复气泡）
oone-browser start --url "https://example.com"
oone-browser start --managed

# 2. 纯只读状态与多标签页协同（含 --tab 定向与 tab close）
oone-browser status
oone-browser tabs
oone-browser tab <target_id>
oone-browser tab close <target_id>

# 3. 零 Runtime.enable 紧凑语义快照（含增量 --since & 定向 --tab）+ 毫秒级区域速读 + 拟人交互
oone-browser snapshot
oone-browser snapshot --since last --tab <target_id>
oone-browser read --region 410,65,830,680 --max-chars 3000
oone-browser hover --ref e5
oone-browser click --ref e3
"需要输入的文本" | oone-browser type --stdin --ref e2 --clear
oone-browser scroll --dy 500 --ref e1
oone-browser wait --reset-pacing

# 4. 单进程单轮批执行（支持 match / hover / wait_text / assert_text / read / follow_new_tab；Windows 含中文推荐 --steps-file）
oone-browser batch --steps-file steps.json

# 5. 按需截屏（遇到 pua_spans 直接传其 bbox 精准微裁省视觉 Token）
oone-browser screenshot --clip 120,220,164,30 --format jpeg --quality 85

# 6. 显式人工接管、零 DOM 覆盖层控制与零 Token 等待恢复（不断对话）
oone-browser overlay status
oone-browser overlay start
oone-browser overlay stop
oone-browser show
oone-browser pause --reason "user_login"
oone-browser await-resume
oone-browser resume

# 7. 高频固定流程 0 Token 配方录制、回放与改版自愈（严禁用于非固定/探索性任务！）
oone-browser recipe record-start daily_export
oone-browser recipe record-stop
oone-browser recipe list
oone-browser recipe run daily_export --var date=2026-12-24 --dry-run
oone-browser recipe run daily_export --var date=2026-12-24 --confirm-policy by_risk
oone-browser recipe patch daily_export --step 2 --anchor-json '{"role":"button","name":"导出报表"}'
oone-browser recipe run daily_export --var date=2026-12-24 --start-step 2

# 8. 文件上传下载、登录态安全导出导入与零注入只读日志（支持 fetch,xhr 与埋点排除）
oone-browser upload --file ./report.pdf --selector "input[type='file']"
oone-browser downloads --action list
oone-browser state export --out ./session_state.json
oone-browser state import --file ./session_state.json
oone-browser logs --initiator fetch,xhr --exclude-url "track,telemetry,analytics" --limit 30

# 9. 零 LLM 消耗 7×24 后台标签锁定监听（局部防误报 + 脱敏变化摘要 + 保活重连 + 健康告警）
oone-browser watch --url-pattern "*inbox*" --modes title,dom_digest --selector "#unread-list" --include-region-diff --keep-alive --auto-reconnect --on-health-exec-json '["python","notify_health.py"]' --exec-json '["python","handle_event.py"]'

# 10. 结束会话与关闭守护（外部浏览器绝不强杀）
oone-browser stop
oone-browser daemon stop
```

## 响应结构与错误处理

- 每条命令均在 `stdout` 输出单一 UTF-8 JSON 对象：`{ok, command, profile, data, meta, error}`；`meta` 始终包含 `visibility`、`ownership`、`page_tab_count`、`window_count`、`new_tabs_opened`、`resumed_from_pause`、`main_world_fallback`、`dialogs_handled`。
- `batch` 子步失败中止（`all_ok: false`）时，外层统一返回 `ok: false` 与对应非零退出码，同时保留已完成子步明细 `data.results`。
- 原生 JS 弹窗（`alert`/`confirm`/`prompt`）默认按 `--dialog-policy dismiss` 毫秒级自动取消并在 `meta.dialogs_handled` 中上报弹窗内容（可选 `--dialog-policy accept` 或 `--dialog-policy manual` 快速失败返回 `JS_DIALOG_OPEN`），避免页面卡死超时。
- 常见退出码：`0` 成功、`2` 参数错误、`10` 浏览器/守护未启动或端口冲突、`11` 标签页或快照 `@eN` 失效/控件禁用或遮挡/断言失败、`12` 动作或截图超时、`13` 人工暂停/中止或策略拦截（含 `NEW_TAB_BLOCKED`、`JS_DIALOG_OPEN`、`RECIPE_PRECONDITION_MISMATCH`）、`14` 并发锁超时。
- 完整参数与回调配方请按需查阅：
  - `references/cli-reference.md`
  - `references/watch-recipes.md`
